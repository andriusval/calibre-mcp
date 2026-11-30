from qt.core import QCheckBox, QFormLayout, QLabel, QSpinBox, QWidget

from calibre.utils.config import JSONConfig

prefs = JSONConfig('plugins/calibre_mcp')
prefs.defaults['port'] = 8395
prefs.defaults['autostart'] = True
prefs.defaults['allow_writes'] = False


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

        note = QLabel(
            'The server listens on 127.0.0.1 only. When changes are allowed, each change '
            'needs two calls: the client gets a plan first, and applies it only with the token '
            'of that plan. Before each change, the plugin keeps a copy of the library database '
            '(the last 5 copies, in the calibre settings folder under plugins/calibre_mcp_backups). '
            'Removed books go to the calibre trash. After you change this setting, reconnect '
            'the MCP client, so that it gets the new list of tools.'
        )
        note.setWordWrap(True)
        layout.addRow(note)

    def save_settings(self):
        prefs['port'] = self.port.value()
        prefs['autostart'] = self.autostart.isChecked()
        prefs['allow_writes'] = self.allow_writes.isChecked()
