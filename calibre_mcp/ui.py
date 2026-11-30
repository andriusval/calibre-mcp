from qt.core import QApplication, QMenu

from calibre.gui2 import Dispatcher, FunctionDispatcher, error_dialog, info_dialog
from calibre.gui2.actions import InterfaceAction

from calibre_plugins.calibre_mcp.config import prefs
from calibre_plugins.calibre_mcp.server import MCPServer


MAX_KNOWN_JOBS = 200


class GuiJobs:
    # The server thread calls these, and FunctionDispatcher runs them in the GUI thread, because Qt objects need it.
    def __init__(self, gui):
        self.gui = gui
        self.known = {}
        self.convert = FunctionDispatcher(self._convert)
        self.jobs = FunctionDispatcher(self._jobs)

    def _convert(self, book_ids, fmt):
        from calibre.gui2.tools import convert_single_ebook
        try:
            action = self.gui.iactions['Convert Books']
            before = set(action.conversion_jobs)
            # Automatic conversion uses the saved settings and opens no dialog, as calibre does after it adds books.
            jobs, changed, bad = convert_single_ebook(
                self.gui, self.gui.current_db, book_ids, True, fmt, show_no_format_warning=False)
            if jobs:
                action.queue_convert_jobs(jobs, changed, bad, list(book_ids), self.gui.library_view.currentIndex(),
                                          action.book_converted, rows_are_ids=True)
                self.gui.jobs_pointer.start()
            library_id = self.gui.current_db.new_api.library_id
            out = []
            for job in action.conversion_jobs:
                if job not in before:
                    book_id = action.conversion_jobs[job][2]
                    self.known[job.id] = (job, book_id, fmt, library_id)
                    out.append({'job_id': job.id, 'book_id': book_id, 'format': fmt,
                                'description': job.description})
            for job_id in sorted(self.known)[:-MAX_KNOWN_JOBS]:
                del self.known[job_id]
            # A book can lose its input format after the plan, and calibre then does not queue it.
            queued = {j['book_id'] for j in out}
            return {'jobs': out, 'not_queued': [b for b in book_ids if b not in queued]}
        except Exception as e:
            return {'error': f'calibre could not start the conversion: {type(e).__name__}: {e}'}

    def _jobs(self, job_ids=None):
        try:
            out = []
            for job_id in sorted(self.known) if job_ids is None else job_ids:
                if job_id not in self.known:
                    out.append({'job_id': job_id, 'state': 'unknown'})
                    continue
                job, book_id, fmt, library_id = self.known[job_id]
                if job.run_state == job.WAITING:
                    state = 'waiting'
                elif job.run_state == job.RUNNING:
                    state = 'running'
                else:
                    state = 'failed' if job.failed else 'stopped' if job.killed else 'finished'
                # A job ends without a last progress message, so the percent can stay below 100.
                percent = 100 if state == 'finished' else job.percent
                row = {'job_id': job_id, 'book_id': book_id, 'library_id': library_id, 'format': fmt, 'state': state,
                       'percent': percent, 'description': job.description}
                if state == 'failed':
                    row['error'] = (job.details or '')[-1500:]
                out.append(row)
            return out
        except Exception as e:
            return {'error': f'calibre could not read the jobs: {type(e).__name__}: {e}'}


class MCPAction(InterfaceAction):
    name = 'Calibre MCP'
    action_spec = ('MCP', None, 'Serve this library to MCP clients such as Claude', None)
    action_type = 'current'
    dont_add_to = frozenset(['context-menu', 'context-menu-device'])

    def genesis(self):
        self.server = None
        # The server thread reads this; only the GUI thread replaces it.
        # The library isn't open yet during genesis().
        self.db = None
        # get_icons is injected into plugin modules by calibre; passing the
        # plugin name lets icon themes override it.
        self.qaction.setIcon(get_icons('images/icon.svg', 'Calibre MCP'))  # noqa: F821
        self.menu = QMenu(self.gui)
        self.menu.aboutToShow.connect(self.rebuild_menu)
        self.qaction.setMenu(self.menu)
        self.qaction.triggered.connect(self.show_status)

    def initialization_complete(self):
        self.db = self.gui.current_db.new_api
        if prefs['autostart']:
            self.start_server(quiet=True)

    def library_changed(self, db):
        self.db = db.new_api

    def shutting_down(self):
        self.stop_server()
        return True

    # server lifecycle

    def start_server(self, quiet=False):
        if self.server is not None and self.server.running:
            return
        # Dispatcher runs the refresh in the GUI thread, as calibre does for changes from its content server.
        server = MCPServer(lambda: self.db, prefs['port'], allow_writes=lambda: prefs['allow_writes'],
                           notify=Dispatcher(self.gui.handle_changes_from_server),
                           backup_policy=lambda: {
                               'daily': prefs['backup_daily'], 'daily_keep': prefs['backup_daily_keep'],
                               'each_write': prefs['backup_each_write'],
                               'each_write_keep': prefs['backup_each_write_keep']},
                           gui=GuiJobs(self.gui))
        try:
            server.start()
        except OSError as e:
            if not quiet:
                error_dialog(self.gui, 'Calibre MCP',
                             f'Could not listen on port {prefs["port"]}: {e}', show=True)
            print(f'calibre-mcp: could not start on port {prefs["port"]}: {e}')
            return
        self.server = server

    def stop_server(self):
        if self.server is not None:
            self.server.stop()
            self.server = None

    def restart_server(self):
        self.stop_server()
        self.start_server()

    # menu

    def rebuild_menu(self):
        m = self.menu
        m.clear()
        running = self.server is not None and self.server.running
        status = m.addAction(f'Running at {self.server.url}' if running else 'Stopped')
        status.setEnabled(False)
        m.addSeparator()
        if running:
            m.addAction('Copy "claude mcp add" command', self.copy_command)
            m.addAction('Stop server', self.stop_server)
        else:
            m.addAction('Start server', self.start_server)
        m.addSeparator()
        m.addAction('Settings…', self.show_settings)

    def command(self):
        return f'claude mcp add --transport http calibre {self.server.url}'

    def copy_command(self):
        QApplication.clipboard().setText(self.command())

    def show_status(self):
        if self.server is not None and self.server.running:
            info_dialog(self.gui, 'Calibre MCP',
                        f'Serving this library at {self.server.url}\n\n'
                        f'Add it to Claude Code with:\n{self.command()}',
                        show=True, show_copy_button=True)
        else:
            info_dialog(self.gui, 'Calibre MCP',
                        'The server is stopped. Start it from this button\'s menu.',
                        show=True)

    def show_settings(self):
        self.interface_action_base_plugin.do_user_config(self.gui)
