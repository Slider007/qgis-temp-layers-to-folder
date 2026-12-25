import os

from qgis.core import (Qgis, QgsCoordinateReferenceSystem, QgsIconUtils, QgsProject, QgsSettings,
                       QgsVectorLayer)
from qgis.gui import QgsFileWidget, QgsProjectionSelectionWidget
from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices, QPalette
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from . import copier, packager, saver

SETTINGS = "temp_layers_to_folder/"
MODE_TEMP, MODE_PACKAGE = "temp", "package"
BOX_TITLES = {MODE_TEMP: "Временные слои проекта", MODE_PACKAGE: "Слои проекта"}

CHECKED = Qt.CheckState.Checked
UNCHECKED = Qt.CheckState.Unchecked
ROLE_ID = Qt.ItemDataRole.UserRole


class WrapLabel(QLabel):
    """Пояснение с переносом строк, которое честно говорит раскладке свою высоту.

    Обычный QLabel с wordWrap сообщает минимум в одну строку, а рисует пять: при
    уменьшении окна раскладка отдаёт недостающие пиксели за счёт соседей, и кнопки
    списка ложатся поверх самого списка."""

    def __init__(self, text=""):
        super().__init__(text)
        self.setWordWrap(True)
        policy = self.sizePolicy()
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fix_height()

    def setText(self, text):
        super().setText(text)
        self._fix_height()

    def _fix_height(self):
        """Высота под текущую ширину — как настоящий минимум: раскладка перестаёт
        считать, что подпись уместится в одну строку."""
        width = self.width()
        if width > 0:
            self.setMinimumHeight(self.heightForWidth(width))


def _muted(label):
    """Приглушённый цвет пояснения — из палитры, а не «gray»: жёсткий цвет не виден
    на тёмной теме QGIS. Цвет текста смешивается с цветом фона."""
    palette = label.palette()
    role = label.foregroundRole()
    text, back = palette.color(role), palette.color(QPalette.ColorRole.Window)
    palette.setColor(role, QColor((text.red() + back.red()) // 2,
                                  (text.green() + back.green()) // 2,
                                  (text.blue() + back.blue()) // 2))
    label.setPalette(palette)
    return label


def _bool(value, default):
    if value is None:
        return default
    if isinstance(value, str):
        return value.lower() in ("true", "1", "yes")
    return bool(value)


class SaveTempLayersDialog(QDialog):
    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.project = QgsProject.instance()
        self._busy = False
        self._cancel = False

        self.setWindowTitle("Сохранение временных слоёв")
        # без setMinimumWidth: явный минимум отменяет минимум раскладки, и строка
        # режима сборки с флажком «Создать архив» обрезается
        root = QVBoxLayout(self)

        # --- какие слои, куда и как
        form = QFormLayout()
        self.mode_temp = QRadioButton("Сохранить только временные слои")
        self.mode_package = QRadioButton("Собрать все слои в папку data_all")
        self.mode_package.setToolTip(
            "Слои, свои картинки и свободные шрифты копируются в папку data_all рядом с файлом "
            "проекта,\nпроект переключается на них и сохраняется — исходные файлы можно удалить.\n"
            "Онлайн-слои (WMS, XYZ) остаются онлайн-слоями.")
        self._radios = {MODE_TEMP: self.mode_temp, MODE_PACKAGE: self.mode_package}
        mode_col = QVBoxLayout()
        mode_col.addWidget(self.mode_temp)
        mode_col.addWidget(self.mode_package)
        self.mode_label = QLabel("Режим:")  # поле — не виджет, buddy ставим сами
        self.mode_label.setBuddy(self.mode_temp)
        form.addRow(self.mode_label, mode_col)

        self.folder = QgsFileWidget()
        self.folder.setStorageMode(saver._enum(QgsFileWidget, "StorageMode", "GetDirectory"))
        self.folder.setDialogTitle("Папка для сохранения")
        self.folder.setToolTip("По умолчанию — папка «{}» рядом с файлом проекта: если её нет, "
                               "она будет создана. Можно выбрать и другую.".format(copier.DATA_SUBDIR))
        self.folder_label = QLabel("Папка:")
        self.folder_label.setBuddy(self.folder)
        form.addRow(self.folder_label, self.folder)

        self.format = QComboBox()
        for f in saver.FORMATS:
            self.format.addItem(f["label"], f["key"])
        self.format.setToolTip(
            "«Оставить родные форматы файлов» — файлы слоёв копируются как есть, со всеми "
            "сопутствующими файлами (.shx, .dbf, .prj, .tfw, стили).\n"
            "GeoPackage и другие файлы с несколькими слоями копируются один раз. "
            "Так собираются и облака точек с сетками.\n"
            "Слои без файла (в памяти, из баз) сохраняются в GeoPackage, как и слои со сменой "
            "системы координат.")
        form.addRow("Формат:", self.format)

        self.crs = QgsProjectionSelectionWidget()
        self.crs.setOptionVisible(
            saver._enum(QgsProjectionSelectionWidget, "CrsOption", "CrsNotSet"), True)
        self.crs.setNotSetText("Не менять (как у каждого слоя)")
        self.crs.setDialogTitle("Система координат для сохранения")
        self.crs.setToolTip("Слои в другой СК будут перепроецированы при сохранении. "
                            "Растры перепроецируются в GeoTIFF (ближайший сосед).")
        form.addRow("Система координат:", self.crs)

        self.gpkg_name = QLineEdit()
        self.gpkg_name.setPlaceholderText("temporary_layers")
        self.gpkg_name_label = QLabel("Имя файла .gpkg:")
        self.gpkg_name_label.setBuddy(self.gpkg_name)
        form.addRow(self.gpkg_name_label, self.gpkg_name)
        root.addLayout(form)
        # отдельной строкой, а не в форме: QFormLayout обрезает переносимый текст
        self.package_hint = _muted(WrapLabel())
        root.addWidget(self.package_hint)

        # --- список слоёв
        box = self.layers_box = QGroupBox()
        box_layout = QVBoxLayout(box)
        # иначе при уменьшении окна строка кнопок ложится поверх нижних строк списка
        box_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.layers = QListWidget()
        self.layers.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.layers.setMinimumHeight(140)  # в режиме «все слои» список бывает длинным
        box_layout.addWidget(self.layers)
        row = QHBoxLayout()
        self.btn_all = QPushButton("Выбрать все")
        self.btn_none = QPushButton("Снять все")
        self.btn_refresh = QPushButton("Обновить список")
        self.count_label = QLabel()
        for w in (self.btn_all, self.btn_none, self.btn_refresh):
            row.addWidget(w)
        row.addStretch()
        row.addWidget(self.count_label)
        box_layout.addLayout(row)
        root.addWidget(box, 2)  # список и журнал делят свободную высоту окна 2 : 1

        # --- параметры
        self.replace = QCheckBox("Заменить временные слои в проекте сохранёнными")
        self.replace.setToolTip("Слои проекта переключатся на сохранённые файлы и перестанут быть "
                                "временными. Стиль, порядок и связи сохранятся.")
        self.styles = QCheckBox("Сохранить стили слоёв")
        self.styles.setToolTip("Файл .qml рядом с данными или стиль по умолчанию внутри GeoPackage — "
                               "при открытии файла стиль подхватится сам.")
        self.overwrite = QCheckBox("Перезаписывать существующие файлы")
        self.overwrite.setToolTip("Если выключено, к имени добавится _2, _3…")
        self.pkg_structure = QCheckBox("Сохранять структуру папок")
        self.pkg_structure.setToolTip(
            "Файлы слоёв ложатся в data_all по тем же подпапкам, что и исходные:\n"
            "• «data/ЛЕС/лес.shp» → «data_all/ЛЕС/лес.shp»;\n"
            "• файл прямо в папке проекта → «data_all/<имя>»;\n"
            "• другая папка проекта → «data_all/<путь от папки проекта>»;\n"
            "• файл вне проекта → «data_all/external_links/<последние 3 папки пути>» "
            "(от домашней папки или от диска).\n"
            + ("Растры, облака точек и сетки — по тем же правилам, но в data_all/raster, "
               "data_all/pointcloud и data_all/mesh.\n" if copier.SPLIT_BY_TYPE else "")
            + "Без флажка всё ложится прямо в data_all. Слои в памяти и из баз — всегда в саму "
            "data_all. Значки — в data_all/symbols.")
        self.pkg_archive = QCheckBox("Создать архив для заказчика")
        self.pkg_archive.setToolTip("Рядом с проектом появится архив «<проект>_архив_<дата>.zip»: "
                                    "проект, data_all и «Состав.txt» — для передачи заказчику.")
        self.pkg_fonts = QCheckBox("Скопировать в data_all/fonts шрифты со свободной лицензией")
        self.pkg_fonts.setToolTip("Шрифты подписей, значков и макетов. Платные и шрифты без указанной "
                                  "лицензии не копируются — они перечисляются в «Состав.txt».")
        self._pkg_widgets = (self.pkg_structure, self.pkg_archive, self.pkg_fonts)
        for w in (self.replace, self.styles, self.overwrite) + self._pkg_widgets:
            root.addWidget(w)
        hint = _muted(WrapLabel("Растры сохраняются отдельными файлами, в каком бы формате ни "
                                "сохранялись остальные слои."))
        hint.setToolTip("Без смены системы координат растры копируются как есть; VRT и растры из "
                        "баз данных переводятся в GeoTIFF, со сменой СК — перепроецируются в GeoTIFF.")
        root.addWidget(hint)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        root.addWidget(self.progress)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setVisible(False)
        # без жёсткого предела: итог по 20 слоям не придётся листать по три строки —
        # журнал растёт вместе с окном
        self.log.setMinimumHeight(90)
        root.addWidget(self.log, 1)

        self.buttons = QDialogButtonBox()
        self.btn_save = self.buttons.addButton("Сохранить", QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_close = self.buttons.addButton("Закрыть", QDialogButtonBox.ButtonRole.RejectRole)
        # «Открыть папку» — вне QDialogButtonBox: тот сам показывает все свои кнопки
        self.btn_open = QPushButton("Открыть папку")
        self.btn_open.setVisible(False)
        bottom = QHBoxLayout()
        bottom.addWidget(self.btn_open)
        bottom.addWidget(self.buttons, 1)
        root.addLayout(bottom)
        self._last_folder = ""

        # --- сигналы
        self.btn_save.clicked.connect(self.run)
        self.btn_close.clicked.connect(self.reject)
        self.btn_open.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(self._last_folder)))
        self.btn_all.clicked.connect(lambda: self._set_all(CHECKED))
        self.btn_none.clicked.connect(lambda: self._set_all(UNCHECKED))
        self.btn_refresh.clicked.connect(self.refresh)
        self.layers.itemChanged.connect(self._update_count)
        self.pkg_archive.toggled.connect(self._update_package_hint)
        self.format.currentIndexChanged.connect(self._format_changed)

        self._mode = MODE_TEMP  # до чтения настроек: сигналы ниже уже спрашивают режим
        self._load_settings()
        self._format_changed()
        self._apply_mode()
        for radio in self._radios.values():
            radio.toggled.connect(self._mode_changed)
        # с родными форматами в списке появляются облака точек и сетки
        self.format.currentIndexChanged.connect(self.refresh)
        self.pkg_structure.toggled.connect(self._update_package_hint)
        self.refresh()

    # ------------------------------------------------------------ настройки
    def _load_settings(self):
        s = QgsSettings()
        self._saved_folder = s.value(SETTINGS + "folder", "") or ""
        self._folder_for = None  # файл проекта, для которого подставлена папка
        self._sync_folder()
        # ключ «output_format», а не прежний «format»: с версии 1.2.0 по умолчанию
        # файл на каждый слой, и старый сохранённый выбор сбрасывается один раз
        idx = self.format.findData(s.value(SETTINGS + "output_format", saver.FORMATS[0]["key"]))
        self.format.setCurrentIndex(max(idx, 0))
        self.gpkg_name.setText(s.value(SETTINGS + "gpkg_name", "temporary_layers"))
        self.replace.setChecked(_bool(s.value(SETTINGS + "replace"), True))
        mode = s.value(SETTINGS + "mode", MODE_TEMP)
        self._mode = mode if mode in self._radios else MODE_TEMP  # бывший режим «все слои» — к временным
        self._radios[self._mode].setChecked(True)
        self.pkg_archive.setChecked(_bool(s.value(SETTINGS + "pkg_archive"), True))
        self.pkg_structure.setChecked(_bool(s.value(SETTINGS + "keep_structure"), False))
        self.pkg_fonts.setChecked(_bool(s.value(SETTINGS + "pkg_fonts"), True))
        self.styles.setChecked(_bool(s.value(SETTINGS + "styles"), True))
        self.overwrite.setChecked(_bool(s.value(SETTINGS + "overwrite"), False))
        crs = QgsCoordinateReferenceSystem()
        authid, wkt = s.value(SETTINGS + "crs_authid", ""), s.value(SETTINGS + "crs_wkt", "")
        if authid:
            crs = QgsCoordinateReferenceSystem(authid)
        if not crs.isValid() and wkt:
            crs = QgsCoordinateReferenceSystem.fromWkt(wkt)
        self.crs.setCrs(crs)

    def _default_folder(self):
        """Папка data рядом с файлом проекта; у несохранённого проекта — пусто."""
        base = self.project.absolutePath()
        return os.path.join(base, copier.DATA_SUBDIR) if base else ""

    def _sync_folder(self):
        """Папка по умолчанию — data рядом с проектом: подставляется при открытии окна
        и при смене проекта (открыли другой, сохранили под другим именем). Папку,
        выбранную для того же проекта вручную, не сбрасывает. У несохранённого
        проекта — последняя папка, куда сохраняли."""
        project_file = self.project.fileName()
        if project_file == self._folder_for:
            return
        self._folder_for = project_file
        self.folder.setFilePath(self._default_folder() or self._saved_folder)

    def _save_settings(self):
        s = QgsSettings()
        self._saved_folder = self.folder.filePath()
        s.setValue(SETTINGS + "folder", self._saved_folder)
        s.setValue(SETTINGS + "output_format", self.format.currentData())
        s.remove(SETTINGS + "format")
        s.setValue(SETTINGS + "gpkg_name", self.gpkg_name.text())
        s.setValue(SETTINGS + "mode", self._mode)
        s.setValue(SETTINGS + "pkg_archive", self.pkg_archive.isChecked())
        s.setValue(SETTINGS + "keep_structure", self.pkg_structure.isChecked())
        s.setValue(SETTINGS + "pkg_fonts", self.pkg_fonts.isChecked())
        s.setValue(SETTINGS + "replace", self.replace.isChecked())
        s.remove(SETTINGS + "replace_all")  # от режима «все слои», убранного в 1.6.0
        s.setValue(SETTINGS + "styles", self.styles.isChecked())
        s.setValue(SETTINGS + "overwrite", self.overwrite.isChecked())
        crs = self.crs.crs()
        s.setValue(SETTINGS + "crs_authid", crs.authid() if crs.isValid() else "")
        s.setValue(SETTINGS + "crs_wkt", crs.toWkt() if crs.isValid() else "")

    # ------------------------------------------------------------ режим
    def _apply_mode(self):
        package = self._mode == MODE_PACKAGE
        # при сборке слои всегда переключаются, а папка — data_all рядом с проектом
        self.replace.setVisible(not package)
        self.overwrite.setVisible(not package)
        self.folder.setVisible(not package)
        self.folder_label.setVisible(not package)
        for w in self._pkg_widgets:
            w.setVisible(package)
        self.layers_box.setTitle(BOX_TITLES[self._mode])
        self.btn_save.setText("Собрать" if package else "Сохранить")
        self._format_changed()
        self._update_package_hint()

    def _mode_changed(self, *_):
        mode = next(m for m, radio in self._radios.items() if radio.isChecked())
        if mode == self._mode:
            return  # сигнал от кнопки, которую выключили
        self._mode = mode
        self._apply_mode()
        self.refresh()

    def _update_package_hint(self, *_):
        package = self._mode == MODE_PACKAGE
        self.package_hint.setVisible(package)
        if not package:
            return
        if not self.project.fileName():
            self.package_hint.setText("Проект ещё не сохранён — сначала будет предложено сохранить его: "
                                      "папка data_all появится рядом с файлом проекта.")
            return
        text = ("Файлы слоёв скопируются в «{}» как есть" if self._native() else
                "Слои скопируются в «{}» в выбранном формате").format(packager.data_dir(self.project))
        text += (", по тем же подпапкам, что и исходные" if self.pkg_structure.isChecked()
                 else ", все в одну папку")
        text += "; проект переключится на них и сохранится."
        if self.pkg_archive.isChecked():
            text += " Рядом с проектом появится архив «{}.zip».".format(packager.archive_name(self.project))
        self.package_hint.setText(text)

    def _native(self):
        return bool(saver.FORMATS_BY_KEY[self.format.currentData()].get("native"))

    def _find(self):
        if self._mode == MODE_PACKAGE:
            return packager.find_layers(self.project, self._native())
        return saver.find_layers(self.project, temporary_only=True)

    def busy(self):
        return self._busy

    # ------------------------------------------------------------ список
    def _add_item(self, layer, text, fmt="{}   ({})"):
        item = QListWidgetItem(fmt.format(layer.name(), text))
        try:
            item.setIcon(QgsIconUtils.iconForLayer(layer))
        except Exception:
            pass
        self.layers.addItem(item)
        return item

    def refresh(self, *_):
        self._sync_folder()
        unchecked = {it.data(ROLE_ID) for it in self._items() if it.checkState() != CHECKED}
        self.layers.blockSignals(True)
        self.layers.clear()
        items, skipped = self._find()
        for layer, kind, temporary in items:
            item = self._add_item(layer, saver.describe(layer, kind, temporary))
            item.setData(ROLE_ID, layer.id())
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(UNCHECKED if layer.id() in unchecked else CHECKED)
        for layer, reason in skipped:  # видно, но выбрать нельзя
            item = self._add_item(layer, reason, "{}   — {}")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            item.setToolTip(saver.MLS_HINT if reason == saver.MLS_NOT_LOADED else reason)
        if self.layers.count() == 0:
            item = QListWidgetItem("В проекте нет временных слоёв" if self._mode == MODE_TEMP
                                   else "В проекте нет слоёв")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.layers.addItem(item)
        self.layers.blockSignals(False)
        self._update_count()
        self._update_package_hint()  # окно немодальное: проект могли сохранить под другим именем

    def _items(self):
        for i in range(self.layers.count()):
            item = self.layers.item(i)
            if item.data(ROLE_ID):
                yield item

    def _set_all(self, state):
        for item in self._items():
            item.setCheckState(state)

    def _update_count(self, *_):
        items = list(self._items())
        checked = sum(1 for it in items if it.checkState() == CHECKED)
        self.count_label.setText("выбрано {} из {}".format(checked, len(items)))
        self.btn_save.setEnabled(checked > 0 and not self._busy)

    def _format_changed(self, *_):
        # в пакете общий GeoPackage называется по проекту
        single = saver.FORMATS_BY_KEY[self.format.currentData()]["single"] and self._mode != MODE_PACKAGE
        self.gpkg_name.setVisible(single)
        self.gpkg_name_label.setVisible(single)
        self._update_package_hint()

    # ------------------------------------------------------------ сохранение
    def _selected(self):
        by_id = {item[0].id(): item for item in self._find()[0]}
        return [by_id[it.data(ROLE_ID)] for it in self._items()
                if it.checkState() == CHECKED and it.data(ROLE_ID) in by_id]

    def _on_progress(self, i, total, name):
        self.progress.setMaximum(max(total, 1))
        self.progress.setValue(i)
        self.progress.setFormat("{} / {}  {}".format(i, total, name) if name else "%v / %m")
        QApplication.processEvents()

    def run(self):
        if self._mode == MODE_PACKAGE:
            return self._run_package()
        folder = self.folder.filePath().strip()
        if not folder:
            QMessageBox.warning(self, self.windowTitle(), "Выберите папку для сохранения.")
            return
        default = self._default_folder()
        is_default = bool(default) and os.path.normcase(os.path.abspath(folder)) == \
            os.path.normcase(os.path.abspath(default))
        if not os.path.isdir(folder) and not is_default:  # data рядом с проектом создаётся без вопроса
            answer = QMessageBox.question(
                self, self.windowTitle(),
                "Папка не существует:\n{}\n\nСоздать её?".format(folder))
            if answer != QMessageBox.StandardButton.Yes:
                return

        items = self._selected()
        if not items:
            QMessageBox.information(self, self.windowTitle(),
                                    "Выбранные слои больше не найдены — список обновлён.")
            self.refresh()
            return

        self._start()
        try:
            results = saver.save_layers(
                self.project, items, folder, self.format.currentData(),
                gpkg_name=self.gpkg_name.text().strip() or "temporary_layers",
                replace=self.replace.isChecked(),
                save_styles=self.styles.isChecked(),
                overwrite=self.overwrite.isChecked(),
                crs=self.crs.crs(),
                progress=self._on_progress,
                is_cancelled=lambda: self._cancel,
            )
        except saver.Cancelled:
            results = None
            self.log.appendPlainText("Отменено.")
        except Exception as e:  # noqa: BLE001
            results = None
            self.log.appendPlainText("Ошибка: {}".format(saver.error_text(e, folder)))
        finally:
            self._finish()

        if results is not None:
            self._report(results, folder)
        self.refresh()

    def _start(self):
        self._save_settings()
        self._busy = True
        self._cancel = False
        self._set_controls_enabled(False)
        self.progress.setVisible(True)
        self.log.clear()
        self.log.setVisible(True)
        self.btn_open.setVisible(False)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)

    def _finish(self):
        QApplication.restoreOverrideCursor()
        self._busy = False
        self._set_controls_enabled(True)

    def _run_package(self):
        items = self._selected()
        if not items:
            self.refresh()
            return
        if not self._ensure_project_saved():
            return
        edited = [l.name() for l, _kind, temporary in items
                  if isinstance(l, QgsVectorLayer) and not temporary and l.isEditable() and l.isModified()]
        if edited:
            QMessageBox.warning(self, self.windowTitle(),
                                "Сначала сохраните или отмените правки в слоях:\n\n" + "\n".join(edited))
            return
        crs = self.crs.crs()
        text = ("Слои ({}) будут скопированы в папку:\n{}\n\nПроект переключится на эти копии и "
                "будет сохранён. Исходные файлы не удаляются.").format(
                    len(items), packager.data_dir(self.project))
        if crs.isValid():
            text += "\n\nСистема координат слоёв и проекта: {}.".format(crs.authid() or crs.description())
        structure = self.pkg_structure.isChecked()
        if self._native():
            text += ("\n\nФайлы слоёв копируются как есть, в своих форматах и со всеми "
                     "сопутствующими файлами. Слои в памяти и из баз, а также слои со сменой "
                     "системы координат сохраняются в GeoPackage.")
        if structure:
            text += ("\n\nПодпапки — как у исходных файлов: data/… → data_all/…, "
                     "другие папки проекта — с тем же путём, файлы вне папки проекта — в "
                     "data_all/external_links/.")
            if copier.SPLIT_BY_TYPE:
                text += (" Растры, облака точек и сетки — так же, но в data_all/raster/, "
                         "data_all/pointcloud/ и data_all/mesh/.")
            text += " Слои в памяти и из баз — в саму data_all."
            flat = packager.flat_in_data_dir(self.project, items)
            if flat:
                text += ("\n\nСлоёв, уже собранных в data_all без подпапок: {} — они останутся там же. "
                         "Их исходные папки проекту больше не известны, поэтому разложить их "
                         "по подпапкам нельзя. Нужна раскладка — соберите версию проекта, "
                         "сохранённую до прошлой сборки.").format(len(flat))
        else:
            text += "\n\nВсе файлы лягут прямо в data_all, без подпапок."
        if self.pkg_archive.isChecked():
            text += "\n\nЗатем рядом с проектом будет собран архив «{}.zip».".format(
                packager.archive_name(self.project))
        text += "\n\nПродолжить?"
        if QMessageBox.question(self, self.windowTitle(), text) != QMessageBox.StandardButton.Yes:
            return

        self._start()
        result = None
        try:
            result = packager.consolidate_project(
                self.project, items, self.format.currentData(), crs=crs,
                save_styles=self.styles.isChecked(), include_fonts=self.pkg_fonts.isChecked(),
                save_project=lambda: self.iface.actionSaveProject().trigger(),
                progress=self._on_progress, is_cancelled=lambda: self._cancel,
                make_archive=self.pkg_archive.isChecked(), keep_structure=structure)
        except saver.Cancelled:
            self.log.appendPlainText("Отменено. Часть слоёв могла уже переключиться на data_all — "
                                     "проект не сохранён, можно закрыть его без сохранения.")
        except Exception as e:  # noqa: BLE001
            self.log.appendPlainText("Ошибка: {}".format(
                saver.error_text(e, packager.data_dir(self.project))))
        finally:
            self._finish()
        if result is not None:
            self._report_package(result)
        self.refresh()

    def _ensure_project_saved(self):
        """Копия для пакета строится из файла проекта — он должен быть сохранён."""
        if self.project.fileName() and not self.project.isDirty():
            return True
        answer = QMessageBox.question(
            self, self.windowTitle(),
            "Пакет собирается из сохранённого файла проекта.\n\nСохранить проект сейчас?")
        if answer != QMessageBox.StandardButton.Yes:
            return False
        self.iface.actionSaveProject().trigger()
        if self.project.fileName() and not self.project.isDirty():
            self._update_package_hint()
            return True
        QMessageBox.warning(self, self.windowTitle(),
                            "Проект не сохранён, поэтому сборка отменена.\n\nСохраните проект "
                            "(«Проект → Сохранить») и нажмите «Собрать» ещё раз.")
        return False

    def _report_package(self, pkg):
        folder = os.path.dirname(pkg["data_dir"])
        failed = [r for r in pkg["results"] if not r["ok"]]
        for r in pkg["results"]:
            line = "{} {}".format("✔" if r["ok"] else "✘", r["name"])
            if r["ok"]:
                line += " → " + r["rel"]
            if r["message"]:
                line += "  [{}]".format(r["message"])
            self.log.appendPlainText(line)
        if pkg["already"]:
            self.log.appendPlainText("Уже были в data_all: " + ", ".join(pkg["already"]))
        if pkg["images"]:
            self.log.appendPlainText("Свои картинки: {} шт. {}".format(
                len(pkg["images"]), pkg["images_where"] or "в data_all/images"))
        fonts = pkg["fonts"]
        if fonts["free"]:
            self.log.appendPlainText("Шрифты в data_all/fonts: " + ", ".join(sorted(fonts["free"])))
        if fonts["paid"]:
            self.log.appendPlainText("Платные шрифты (не вложены): " + ", ".join(fonts["paid"]))
        if fonts["unknown"]:
            self.log.appendPlainText("Шрифты без указанной лицензии (не вложены): " + ", ".join(fonts["unknown"]))
        if fonts["missing"]:
            self.log.appendPlainText("Не найдены шрифты: " + ", ".join(fonts["missing"]))
        if pkg["excluded"]:
            self.log.appendPlainText("Не в data_all и не в архиве: " + ", ".join(pkg["excluded"]))
        self.log.appendPlainText("\nПроект сохранён, слои — в " + pkg["data_dir"])
        if pkg["zip"]:
            self.log.appendPlainText("Архив: " + pkg["zip"])
        self._last_folder = folder
        self.btn_open.setVisible(True)
        level = "Success" if not failed else "Warning"
        done = os.path.basename(pkg["zip"]) if pkg["zip"] else "слои собраны в " + packager.DATA_DIR
        self.iface.messageBar().pushMessage(
            "Сборка проекта", "Готово: " + done,
            level=saver._enum(Qgis, "MessageLevel", level), duration=10)

    def _report(self, results, folder):
        ok = [r for r in results if r["ok"]]
        failed = [r for r in results if not r["ok"]]
        for r in results:
            mark = "✔" if r["ok"] else "✘"
            line = "{} {}".format(mark, r["name"])
            if r["path"]:
                line += " → " + r["path"].replace(folder.rstrip(os.sep) + os.sep, "")
            if r["message"]:
                line += "  [{}]".format(r["message"])
            self.log.appendPlainText(line)

        self.log.appendPlainText("\nПапка: " + folder)
        self._last_folder = folder
        self.btn_open.setVisible(bool(ok))
        text = "Сохранено слоёв: {} из {} в папку {}".format(len(ok), len(results), folder)
        level = "Success" if not failed else "Warning"
        self.iface.messageBar().pushMessage(
            "Временные слои", text, level=saver._enum(Qgis, "MessageLevel", level), duration=8)
        if ok and self.replace.isChecked():
            self.log.appendPlainText(
                "\nСлои проекта теперь ссылаются на сохранённые файлы. "
                "Не забудьте сохранить проект.")

    def _set_controls_enabled(self, enabled):
        for w in tuple(self._radios.values()) + self._pkg_widgets + (
                self.folder, self.format, self.crs, self.gpkg_name, self.layers, self.btn_all,
                self.btn_none, self.btn_refresh, self.replace, self.styles,
                self.overwrite, self.btn_save):
            w.setEnabled(enabled)
        self.btn_close.setText("Закрыть" if enabled else "Отмена")
        if enabled:
            self._update_count()

    def reject(self):
        if self._busy:
            self._cancel = True
            return
        super().reject()
