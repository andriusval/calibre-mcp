from qt.core import QCheckBox, QFormLayout, QGridLayout, QGroupBox, QLabel, QSpinBox, QWidget

from calibre.utils.config import JSONConfig

prefs = JSONConfig('plugins/calibre_mcp')
prefs.defaults['port'] = 8395
prefs.defaults['autostart'] = True
prefs.defaults['allow_writes'] = False
prefs.defaults['backup_daily'] = True
prefs.defaults['backup_daily_keep'] = 7
prefs.defaults['backup_each_write'] = True
prefs.defaults['backup_each_write_keep'] = 7


class ConfigWidget(QWidget):

    def __init__(self):
        QWidget.__init__(self)
        layout = QFormLayout(self)

        self.port = QSpinBox(self)
        self.port.setRange(1024, 65535)
        self.port.setValue(prefs['port'])
        layout.addRow('Port:', self.port)

        self.autostart = QCheckBox('Start the server when calibre starts', self)
        self.autostart.setChecked(prefs['autostart'])
        layout.addRow(self.autostart)

        self.allow_writes = QCheckBox('Allow MCP clients to change the library', self)
        self.allow_writes.setChecked(prefs['allow_writes'])
        layout.addRow(self.allow_writes)

        self.backups = QGroupBox('Database backup strategy', self)
        grid = QGridLayout(self.backups)
        self.backup_daily, self.backup_daily_keep = self._strategy(
            grid, 0, 'Once per day (before the first change of the day)', 'backup_daily')
        self.backup_each_write, self.backup_each_write_keep = self._strategy(
            grid, 1, 'Before each change', 'backup_each_write')
        layout.addRow(self.backups)
        self.allow_writes.toggled.connect(self.backups.setEnabled)
        self.backups.setEnabled(self.allow_writes.isChecked())

        note = QLabel(
            'The server listens on 127.0.0.1 only. When changes are allowed, each change '
            'needs two calls: the client gets a plan first, and applies it only with the token '
            'of that plan. The backups are copies of the library database, in the calibre '
            'settings folder under plugins/calibre_mcp_backups. Removed books go to the calibre '
            'trash. After you change these settings, reconnect the MCP client, so that it gets '
            'the new list of tools.'
        )
        note.setWordWrap(True)
        layout.addRow(note)

    def _strategy(self, grid, row, text, key):
        box = QCheckBox(text, self.backups)
        box.setChecked(prefs[key])
        keep = QSpinBox(self.backups)
        keep.setRange(1, 100)
        keep.setValue(prefs[key + '_keep'])
        keep.setEnabled(box.isChecked())
        box.toggled.connect(keep.setEnabled)
        grid.addWidget(box, row, 0)
        grid.addWidget(QLabel('Copies to keep:', self.backups), row, 1)
        grid.addWidget(keep, row, 2)
        return box, keep

    def save_settings(self):
        prefs['port'] = self.port.value()
        prefs['autostart'] = self.autostart.isChecked()
        prefs['allow_writes'] = self.allow_writes.isChecked()
        prefs['backup_daily'] = self.backup_daily.isChecked()
        prefs['backup_daily_keep'] = self.backup_daily_keep.value()
        prefs['backup_each_write'] = self.backup_each_write.isChecked()
        prefs['backup_each_write_keep'] = self.backup_each_write_keep.value()
