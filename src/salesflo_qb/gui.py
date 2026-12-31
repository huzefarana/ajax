"""Local Windows review screen. Network and SDK work stay off the Tk event loop."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import json
import sqlite3
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .batch import BatchService, SELECTABLE, mapping_key, pakistan_today, parse_date, previous_working_day
from . import __version__, paths
from .domain import DataError, FetchCancelled, decimal_value
from .businesses import Businesses
from .config import Config
from .salesflo.client import check_saved_session
from .salesflo.commercial import advance_tax_info, printed_total_raw
from .salesflo.parsers import SessionExpired

class ConnectionBadge(tk.Frame):
    STATES = {
        'unknown': ('Not checked', '#eef0f3', '#667085', '#98a2b3'),
        'connecting': ('Connecting…', '#fff4d5', '#925c00', '#f5a524'),
        'connected': ('Connected', '#e8f6ee', '#067647', '#12b76a'),
        'expired': ('Sign-in needed', '#fef0ee', '#b42318', '#f04438'),
        'error': ('Connection failed', '#fef0ee', '#b42318', '#f04438'),
        'review': ('Check connection', '#fff4d5', '#925c00', '#f5a524'),
    }

    def __init__(self, parent, name):
        super().__init__(parent, padx=12, pady=7)
        self.name = name
        self.dot = tk.Canvas(self, width=14, height=14, highlightthickness=0)
        self.dot.pack(side='left', padx=(0, 7))
        self.indicator = self.dot.create_oval(3, 3, 11, 11, outline='')
        self.label = tk.Label(self, font=('Segoe UI', 10, 'bold'), borderwidth=0)
        self.label.pack(side='left')
        self.set_state('unknown')

    def set_state(self, state):
        text, background, foreground, dot = self.STATES[state]
        self.connection_state = state
        self.configure(background=background)
        self.dot.configure(background=background)
        self.dot.itemconfigure(self.indicator, fill=dot)
        self.label.configure(text=self.name + ' · ' + text, background=background, foreground=foreground)


class App:
    def __init__(self, root, *, service_factory=BatchService, settings_path=None):
        self.root, self.service_factory = root, service_factory
        self.settings_path = Path(settings_path) if settings_path is not None else paths.settings_file()
        self.service, self.rows, self.busy, self.fetched_dates = None, [], False, None
        self.queue, self.stop = Queue(), Event()
        self.operation = None
        self.connection_task = None
        self.automatic_connection = False
        self.startup_check = None
        root.title(f'Salesflo → QuickBooks | Invoice Import v{__version__}')
        root.geometry('1240x900')
        root.minsize(1050, 820)
        root.configure(background='#f3f5f9')
        root.protocol('WM_DELETE_WINDOW', self.close)
        style = ttk.Style(root)
        style.theme_use('clam')
        style.configure('.', font=('Segoe UI', 10), background='#f3f5f9')
        style.configure('TButton', padding=(12, 8))
        style.configure('Compact.TButton', padding=(8, 4))
        style.configure('Accent.TButton', background='#175cd3', foreground='white')
        style.map('Accent.TButton', background=[('active', '#124aa8'), ('disabled', '#c7d1e2')])
        style.configure('Treeview', rowheight=34, background='white', fieldbackground='white', borderwidth=0)
        style.configure('Treeview.Heading', font=('Segoe UI', 10, 'bold'), padding=(8, 10))
        style.configure('Title.TLabel', font=('Segoe UI', 22, 'bold'), foreground='#162b49')
        settings = self.load_settings()
        self.businesses = Businesses()
        self.businesses.adopt_legacy(settings)
        self.business_list = self.businesses.all()
        self.business_id = settings.get('business_id', 'legacy')
        business = next((b for b in self.business_list if b['business_id'] == self.business_id), None)
        if business is None and self.business_list:
            business = self.business_list[0]
        self.business_id = business['business_id'] if business else None
        if business: settings = {**settings, **business}
        self.business_name = tk.StringVar(value=business['name'] if business else '')
        self.business_origin = tk.StringVar(value=business['origin'] if business else 'Add a business to choose its Salesflo subdomain.')
        self.company_file = tk.StringVar(value=settings.get('company_file', ''))
        self.config_file = tk.StringVar(value=settings.get('config_file', str(paths.default_config())))
        today = pakistan_today().strftime('%d/%m/%Y')
        self.start_date, self.end_date = tk.StringVar(value=today), tk.StringVar(value=today)
        self.company_label = tk.StringVar(value='Connect to the QuickBooks company you want to import into.')
        self.salesflo_label = tk.StringVar(value='Salesflo session not checked. Use Connect / Reconnect Salesflo when sign-in is needed.')
        self.status = tk.StringVar(value='1. Connect QuickBooks   2. Choose settlement dates   3. Fetch and review'
                                   if self.business_id else 'Add a business to choose its Salesflo subdomain and QuickBooks company.')
        self.summary = tk.StringVar(value='No invoices fetched')
        self.controls = []
        body = ttk.Frame(root, padding=24)
        body.pack(fill='both', expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(5, weight=1, minsize=80)
        heading = ttk.Frame(body)
        heading.grid(row=0, column=0, sticky='ew')
        ttk.Label(heading, text='Invoice Import', style='Title.TLabel').pack(side='left')
        ttk.Label(heading, text=f'v{__version__}', font=('Segoe UI', 10, 'bold'),
                  foreground='#475569', background='#e2e8f0', padding=(8, 3)).pack(side='left', padx=10)
        self.salesflo_badge = ConnectionBadge(heading, 'Salesflo')
        self.salesflo_badge.pack(side='right')
        self.quickbooks_badge = ConnectionBadge(heading, 'QuickBooks')
        self.quickbooks_badge.pack(side='right', padx=(0, 10))
        ttk.Label(body, text='Fetch from Salesflo. Review the selection. Import each bill once.').grid(row=1, column=0, sticky='w', pady=(3, 16))
        setup = ttk.LabelFrame(body, text=' Company & connection ', padding=(10, 6))
        setup.grid(row=2, column=0, sticky='ew')
        setup.columnconfigure(1, weight=1)
        business_bar = ttk.Frame(setup)
        business_bar.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 4))
        ttk.Label(business_bar, text='Business').pack(side='left', padx=(0, 12))
        self.business_combo = ttk.Combobox(business_bar, textvariable=self.business_name,
                                         values=[b['name'] for b in self.business_list], state='readonly', width=30)
        self.business_combo.pack(side='left')
        self.business_combo.bind('<<ComboboxSelected>>', self.switch_business)
        self.controls.append(self.business_combo)
        self.button(business_bar, 'Add business', self.add_business, compact=True).pack(side='left', padx=10)
        self.button(business_bar, 'Cash sales', self.cash_settings, compact=True).pack(side='left', padx=(0, 10))
        ttk.Label(business_bar, textvariable=self.business_origin, foreground='#59677a', wraplength=360).pack(side='left')
        ttk.Label(setup, text='QuickBooks file').grid(row=1, column=0, sticky='w', padx=(0, 12))
        entry = ttk.Entry(setup, textvariable=self.company_file)
        entry.grid(row=1, column=1, sticky='ew')
        self.controls.append(entry)
        self.button(setup, 'Connect QuickBooks', self.connect, compact=True).grid(row=1, column=2, padx=(10, 0), sticky='ew')
        ttk.Label(setup, text='Salesflo session file').grid(row=2, column=0, sticky='w', pady=(4, 0))
        entry = ttk.Entry(setup, textvariable=self.config_file)
        entry.grid(row=2, column=1, sticky='ew', pady=(4, 0))
        self.controls.append(entry)
        self.button(setup, 'Browse…', self.browse_config, compact=True).grid(row=2, column=2, padx=(10, 0), pady=(4, 0), sticky='ew')
        self.button(setup, 'Connect / Reconnect Salesflo', self.reconnect_salesflo, compact=True).grid(row=0, column=2, padx=(10, 0), pady=(0, 4), sticky='ew')
        dates = ttk.Frame(body, padding=(0, 10))
        dates.grid(row=3, column=0, sticky='ew')
        ttk.Label(dates, text='Settlement Date', font=('Segoe UI', 11, 'bold')).pack(side='left', padx=(0, 10))
        for label, variable in [('From', self.start_date), ('To', self.end_date)]:
            ttk.Label(dates, text=label).pack(side='left', padx=(0, 6))
            entry = ttk.Entry(dates, width=11, textvariable=variable)
            entry.pack(side='left', padx=(0, 12))
            self.controls.append(entry)
        self.button(dates, 'Today', lambda: self.choose_day(pakistan_today()), compact=True).pack(side='left', padx=(0, 6))
        self.button(dates, 'Yesterday', lambda: self.choose_day(pakistan_today() - timedelta(days=1)), compact=True).pack(side='left')
        self.button(dates, 'Previous working day', lambda: self.choose_day(previous_working_day(pakistan_today())),
                    compact=True).pack(side='left', padx=6)
        self.fetch_button = self.button(dates, 'Fetch invoices', self.fetch, accent=True)
        self.fetch_button.pack(side='right')
        self.retry_button = self.button(dates, 'Retry failed invoices', lambda: self.fetch(retry=True), compact=True)
        self.retry_button.pack(side='right', padx=6)
        toolbar = ttk.Frame(body)
        toolbar.grid(row=4, column=0, sticky='ew', pady=(0, 8))
        self.timing_button = self.button(toolbar, 'Fetch diagnostics', self.show_timings, compact=True)
        self.timing_button.pack(side='right')
        self.button(toolbar, 'Select all ready', lambda: self.select_all(True)).pack(side='left')
        self.button(toolbar, 'Deselect all', lambda: self.select_all(False)).pack(side='left', padx=6)
        self.button(toolbar, 'Match customer / items…', self.map_current).pack(side='left')
        self.button(toolbar, 'Create missing…', self.create_missing).pack(side='left', padx=6)
        ttk.Label(toolbar, text='Click a row for details.', foreground='#59677a').pack(side='right', padx=8)
        table = ttk.Frame(body)
        table.grid(row=5, column=0, sticky='nsew')
        columns = ('pick', 'number', 'customer', 'date', 'amount', 'payment', 'received', 'outstanding', 'status')
        self.tree = ttk.Treeview(table, columns=columns, show='headings', selectmode='browse', height=9)
        for key, title, width in [('pick', 'Select', 54), ('number', 'Salesflo invoice', 128), ('customer', 'Customer', 130),
                                  ('date', 'Settlement Date', 124), ('amount', 'Total', 98), ('payment', 'Payment', 82),
                                  ('received', 'Received', 98), ('outstanding', 'Outstanding', 104), ('status', 'Status', 144)]:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=width, stretch=key == 'customer',
                             anchor='e' if key in ('amount', 'received', 'outstanding') else 'w')
        scroll = ttk.Scrollbar(table, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        for status, colour in [('Ready', '#087443'), ('Ready to reconcile', '#087443'), ('Imported', '#175cd3'),
                               ('Already imported', '#59677a'), ('Needs mapping', '#9b6200'), ('Needs review', '#b42318'),
                               ('Failed', '#b42318'), ('Outcome unknown', '#b42318')]:
            self.tree.tag_configure(status, foreground=colour)
        self.tree.bind('<Button-1>', self.click_row)
        self.tree.bind('<space>', self.toggle_focused)
        self.tree.bind('<<TreeviewSelect>>', lambda event: self.show_details())
        detail_frame = ttk.LabelFrame(body, text=' Invoice details ', padding=10)
        detail_frame.grid(row=6, column=0, sticky='ew', pady=(12, 0))
        self.details = tk.Text(detail_frame, height=5, wrap='word', font=('Segoe UI', 10),
                               background='white', relief='flat', padx=8, pady=8, state='disabled')
        detail_scroll = ttk.Scrollbar(detail_frame, orient='vertical', command=self.details.yview)
        self.details.configure(yscrollcommand=detail_scroll.set)
        self.details.pack(side='left', fill='both', expand=True)
        detail_scroll.pack(side='right', fill='y')
        footer = ttk.Frame(body, padding=(0, 12, 0, 0))
        footer.grid(row=7, column=0, sticky='ew')
        ttk.Label(footer, textvariable=self.summary, font=('Segoe UI', 11, 'bold')).pack(side='left')
        self.import_button = ttk.Button(footer, text='Import selected', style='Accent.TButton', command=self.import_selected)
        self.import_button.pack(side='right')
        self.import_button.bind('<Return>', lambda event: self.import_selected())
        self.stop_button = ttk.Button(footer, text='Stop after current invoice', command=self.request_stop, state='disabled')
        self.stop_button.pack(side='right', padx=10)
        self.progress = ttk.Progressbar(body, mode='indeterminate')
        self.progress.grid(row=8, column=0, sticky='ew', pady=(8, 5))
        ttk.Label(body, textvariable=self.status, wraplength=1000).grid(row=9, column=0, sticky='w')
        self.render()
        self.company_file.trace_add('write', lambda *args: self.connection_path_changed('quickbooks'))
        self.config_file.trace_add('write', lambda *args: self.connection_path_changed('salesflo'))
        root.after(100, self.poll)
        root.after_idle(self.auto_connect)

    def button(self, parent, text, callback, accent=False, compact=False):
        button = ttk.Button(parent, text=text, command=callback,
                            style='Accent.TButton' if accent else 'Compact.TButton' if compact else 'TButton')
        self.controls.append(button)
        return button

    def load_settings(self):
        try:
            value = json.loads(self.settings_path.read_text(encoding='utf-8'))
            return {k: v for k, v in value.items() if k in ('company_file', 'config_file', 'business_id') and isinstance(v, str)}
        except (OSError, ValueError, AttributeError):
            return {}

    def save_settings(self):
        if self.business_id:
            self.businesses.save_connection(self.business_id, self.company_file.get(), self.config_file.get())
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.settings_path.with_suffix('.tmp')
        settings = {'company_file': self.company_file.get(), 'config_file': self.config_file.get()}
        if self.business_id: settings['business_id'] = self.business_id
        temporary.write_text(json.dumps(settings, indent=2), encoding='utf-8')
        temporary.replace(self.settings_path)

    def switch_business(self, event=None, *, business_id=None):
        if self.busy: return
        self.business_list = self.businesses.all()
        business = next((b for b in self.business_list if
                         (b['business_id'] == business_id if business_id else b['name'] == self.business_name.get())), None)
        if business is None: return
        self.business_id = business['business_id']
        self.business_name.set(business['name'])
        self.business_origin.set(business['origin'])
        self.business_combo.configure(values=[b['name'] for b in self.business_list])
        self.close_service()
        self.service, self.rows, self.fetched_dates = None, [], None
        self.company_file.set(business['company_file'])
        self.config_file.set(business['config_file'])
        self.quickbooks_badge.set_state('unknown')
        self.salesflo_badge.set_state('unknown')
        self.company_label.set('Connect to this business\'s QuickBooks company before fetching.')
        self.salesflo_label.set('Salesflo session not checked for ' + business['name'])
        self.status.set('Business selected: ' + business['name'] + '. Connect QuickBooks, then fetch customer invoices.')
        self.save_settings()
        self.render()

    def close_service(self):
        close = getattr(self.service, 'close', None)
        if close:
            close()

    def auto_connect(self):
        if self.busy or self.service is not None or not self.business_id:
            return
        config_file = Path(self.config_file.get())
        origin = self.business_origin.get()
        if not config_file.is_file():
            self.salesflo_badge.set_state('review')
            return
        self.salesflo_badge.set_state('connecting')
        self.startup_check = stop = Event()

        def check():
            try:
                check_saved_session(config_file, origin, stop)
                state = 'connected'
            except SessionExpired:
                state = 'expired'
            except FetchCancelled:
                return
            except Exception:
                state = 'error'
            self.queue.put(('startup_salesflo', stop, state))

        Thread(target=check, daemon=True).start()
        if self.company_file.get().strip():
            self.connect(automatic=True)

    def cancel_startup_check(self):
        if self.startup_check is not None:
            self.startup_check.set()
            self.startup_check = None

    def cash_settings(self):
        if self.busy or not self.connection_current(): return
        def show(options):
            customers, saved = options
            window = tk.Toplevel(self.root)
            window.title('Cash sales — ' + self.business_name.get())
            window.transient(self.root)
            window.grab_set()
            frame = ttk.Frame(window, padding=20)
            frame.pack(fill='both', expand=True)
            enabled = tk.BooleanVar(value=bool(saved))
            ttk.Checkbutton(frame, text='Combine cash bills by settlement date', variable=enabled).pack(anchor='w')
            ttk.Label(frame, wraplength=460, text='Combine fully paid cash bills from all loadforms into one invoice per settlement date for the customer below. '
                      'Credit bills always use individual customers. Turn this off to keep every bill with its own customer. '
                      'The app checks Salesflo payments in both modes and creates invoices only.').pack(pady=10)
            ttk.Label(frame, text='QuickBooks cash customer').pack(anchor='w')
            choice = ttk.Combobox(frame, values=sorted(customers, key=str.casefold), state='readonly', width=60)
            choice.set(next((name for name, key in customers.items() if key == saved), ''))
            choice.pack(fill='x', pady=6)
            def save():
                selected = customers.get(choice.get()) if enabled.get() else None
                if enabled.get() and not selected:
                    messagebox.showinfo('Cash sales', 'Select an active QuickBooks cash customer.', parent=window)
                    return
                window.destroy()
                self.fetched_dates = None
                self.work(lambda: self.service.save_cash_option(selected),
                          lambda _: self.status.set('Cash settings saved. Fetch invoices again.'))
            ttk.Button(frame, text='Save', command=save).pack(side='right', pady=8)
            ttk.Button(frame, text='Cancel', command=window.destroy).pack(side='right', padx=8)
        self.work(self.service.cash_options, show)

    def add_business(self):
        if self.busy: return
        window = tk.Toplevel(self.root)
        window.title('Add business')
        window.transient(self.root)
        window.grab_set()
        frame = ttk.Frame(window, padding=20)
        frame.pack(fill='both', expand=True)
        name, subdomain, company = tk.StringVar(), tk.StringVar(), tk.StringVar()
        margin = tk.StringVar(value='0')
        for index, (label, variable) in enumerate((('Business name', name), ('Salesflo subdomain', subdomain), ('QuickBooks file (optional)', company), ('Distribution margin (%)', margin))):
            ttk.Label(frame, text=label).grid(row=index, column=0, sticky='w', padx=(0, 12), pady=8)
            ttk.Entry(frame, textvariable=variable, width=40).grid(row=index, column=1, sticky='ew', pady=8)
        ttk.Label(frame, text='For santex.salesflo.com, enter santex. Purchase cost = TP less margin %.').grid(row=4, column=0, columnspan=2, pady=10)
        def save():
            try:
                business = self.businesses.create(name.get(), subdomain.get(), company.get(), margin.get())
                self.switch_business(business_id=business['business_id'])
            except (DataError, OSError) as error:
                messagebox.showerror('Business could not be saved', str(error), parent=window)
                return
            window.destroy()
        ttk.Button(frame, text='Save business', command=save, style='Accent.TButton').grid(row=5, column=1, sticky='e')

    def create_missing(self):
        if self.busy or not self.connection_current(): return
        row = self.focused_row()
        if row and row.members:
            messagebox.showinfo('Cash sales', 'Use Match customer / items to select existing cash sale items.', parent=self.root)
            return
        if row is None or row.blocked or row.invoice is None or row.commercial is None:
            messagebox.showinfo('Choose an invoice', 'Select a complete fetched invoice first.', parent=self.root)
            return
        window = tk.Toplevel(self.root)
        window.title('Create missing customers and SKUs')
        window.transient(self.root)
        window.grab_set()
        frame = ttk.Frame(window, padding=20)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Create missing records for ' + row.source.invoice_number,
                  font=('Segoe UI', 13, 'bold')).pack(anchor='w')
        ttk.Label(frame, text='Saved mappings are reused. New customers start at zero balance. New SKUs use Salesflo TP and TP less the distribution margin as purchase cost. Match discount, tax and rounding items manually.', wraplength=580).pack(anchor='w', pady=10)
        config_path = Path(self.config_file.get())
        try:
            settings = json.loads(config_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            window.destroy()
            messagebox.showerror('Business settings', 'Cannot read this business configuration.', parent=self.root)
            return
        margin = tk.StringVar(value=str(settings.get('distribution_margin_percent', '0')))
        ttk.Label(frame, text='Distribution margin (%)').pack(anchor='w')
        ttk.Entry(frame, textvariable=margin, width=15).pack(anchor='w', pady=(0, 10))
        templates = {item['FullName']: item['ListID'] for item in self.service.qb['items']
                     if item.get('type') == 'Inventory' and item.get('IsActive') == 'true'}
        template = tk.StringVar()
        ttk.Label(frame, text='Copy accounts from this Inventory Part item (required for new SKUs)').pack(anchor='w')
        ttk.Combobox(frame, values=sorted(templates), textvariable=template, state='readonly', width=65).pack(fill='x', pady=(0, 12))
        def create():
            from .quickbooks.catalog import margin_value
            try:
                value = str(margin_value(margin.get()))
                current = json.loads(config_path.read_text(encoding='utf-8'))
                current['distribution_margin_percent'] = value
                temporary = config_path.with_suffix('.catalog.tmp')
                temporary.write_text(json.dumps(current, indent=2), encoding='utf-8')
                temporary.replace(config_path)
            except (DataError, OSError, ValueError) as error:
                messagebox.showerror('Cannot create records', str(error), parent=window)
                return
            template_id = templates.get(template.get())
            window.destroy()
            def done(rows):
                self.rows = rows
                self.status.set('Missing records mapped. Review matches and invoice details before importing.')
            self.work(lambda: self.service.create_missing_records(row, value, template_id), done)
        ttk.Button(frame, text='Create missing and save mappings', command=create, style='Accent.TButton').pack(side='right')
        ttk.Button(frame, text='Cancel', command=window.destroy).pack(side='right', padx=8)

    def check_business_config(self):
        if not self.business_id:
            raise DataError('Add or select a business first.')
        business = self.businesses.get(self.business_id)
        if Config.read(Path(self.config_file.get()), use_saved_session=False).origin != business['origin']:
            raise DataError('The Salesflo session file must use ' + business['origin'])

    def browse_config(self):
        filename = filedialog.askopenfilename(parent=self.root, title='Select the saved Salesflo session file', filetypes=[('JSON configuration', '*.json')])
        if filename:
            try:
                if self.business_id:
                    business = self.businesses.get(self.business_id)
                    if Config.read(Path(filename), use_saved_session=False).origin != business['origin']:
                        raise DataError('Choose a configuration for this business subdomain.')
                self.config_file.set(str(paths.import_config(filename)))
            except (DataError, OSError, ValueError):
                messagebox.showerror('Configuration could not be imported', 'The selected file could not be copied into the app data folder. Check the configuration and permissions.', parent=self.root)

    def choose_day(self, day):
        value = day.strftime('%d/%m/%Y')
        self.start_date.set(value)
        self.end_date.set(value)

    def work(self, action, done, *, importing=False, reconnecting=False):
        if self.busy: return
        self.busy = True
        self.operation = 'reconnect' if reconnecting else 'import' if importing else 'read'
        for control in self.controls: control.configure(state='disabled')
        if self.connection_task == 'fetch':
            self.fetch_button.configure(text='Cancel fetch', state='normal')
        self.import_button.configure(state='disabled')
        self.stop_button.configure(text='Cancel Salesflo connection' if reconnecting else 'Stop after current invoice',
                                   state='normal' if importing or reconnecting else 'disabled')
        self.stop.clear()
        self.progress.start(12)
        self.status.set('Working…')
        def worker():
            try: self.queue.put(('done', done, action()))
            except FetchCancelled as error:
                self.queue.put(('canceled', None, str(error)))
            except Exception as error:
                message = str(error) if isinstance(error, DataError) else 'The operation stopped because of a local file or application error. Fetch again to reconcile before retrying.'
                self.queue.put(('error', isinstance(error, SessionExpired), message))
        Thread(target=worker, daemon=True).start()

    def poll(self):
        try:
            while True:
                kind, callback, value = self.queue.get_nowait()
                if kind == 'startup_salesflo':
                    if callback is self.startup_check:
                        self.startup_check = None
                        self.salesflo_badge.set_state(value)
                        self.salesflo_label.set({
                            'connected': 'Salesflo connected. Invoice access verified.',
                            'expired': 'Use Connect / Reconnect Salesflo to sign in.',
                            'error': 'Could not verify Salesflo access. Check your connection.',
                        }[value])
                    continue
                if kind == 'progress':
                    if self.connection_task == 'fetch' and self.stop.is_set():
                        continue
                    self.status.set(value)
                    if self.connection_task == 'fetch':
                        if value.startswith('Reading Salesflo settlement dates'):
                            self.quickbooks_badge.set_state('connected')
                        elif value.startswith('Reading invoice '):
                            self.salesflo_badge.set_state('connected')
                    continue
                self.busy = False
                finished_operation = self.operation
                finished_connection = self.connection_task
                self.operation = None
                self.connection_task = None
                self.progress.stop()
                for control in self.controls: control.configure(state='normal')
                self.fetch_button.configure(text='Fetch invoices')
                self.business_combo.configure(state='readonly')
                self.stop_button.configure(text='Stop after current invoice', state='disabled')
                if self.service: self.rows = self.service.rows
                if finished_connection == 'fetch' and (kind == 'canceled' or self.stop.is_set()):
                    self.rows, self.service.rows, self.fetched_dates = [], [], None
                    if self.salesflo_badge.connection_state == 'connecting':
                        self.salesflo_badge.set_state('unknown')
                    self.status.set('Fetch canceled. Change the dates and fetch again.')
                elif kind == 'error':
                    if finished_operation == 'reconnect':
                        self.salesflo_label.set('Sign-in was not completed. The previous saved session was kept; use Reconnect to try again.')
                        self.salesflo_badge.set_state('review')
                    if finished_connection == 'quickbooks':
                        self.quickbooks_badge.set_state('error')
                        self.company_label.set('QuickBooks connection failed. Connect again to check the company.')
                    elif finished_connection == 'fetch' and not callback:
                        if 'QuickBooks' in value:
                            self.quickbooks_badge.set_state('error')
                            if self.salesflo_badge.connection_state == 'connecting': self.salesflo_badge.set_state('unknown')
                        else:
                            self.salesflo_badge.set_state('review')
                    if callback:
                        self.salesflo_label.set('Salesflo session expired. Click Connect / Reconnect Salesflo, then fetch again.')
                        self.salesflo_badge.set_state('expired')
                        self.fetched_dates = None
                        for row in self.rows: row.selected = False
                    self.status.set(value)
                    if not self.automatic_connection:
                        messagebox.showerror('Operation stopped', value, parent=self.root)
                else:
                    try: callback(value)
                    except (DataError, OSError) as error:
                        self.status.set(str(error))
                        messagebox.showerror('Setup could not be saved', str(error), parent=self.root)
                    if getattr(self.service, 'session_warning', ''):
                        self.status.set(self.status.get() + ' ' + self.service.session_warning)
                        self.service.session_warning = ''
                self.automatic_connection = False
                self.render()
        except Empty:
            pass
        self.root.after(100, self.poll)

    def report_progress(self, message):
        self.queue.put(('progress', None, message))

    def connection_path_changed(self, connection):
        if connection == 'quickbooks':
            self.quickbooks_badge.set_state('unknown')
        else:
            self.cancel_startup_check()
            self.salesflo_badge.set_state('unknown')
        self.fetched_dates = None
        for row in self.rows: row.selected = False
        if self.rows: self.render()

    def reconnect_salesflo(self):
        if self.busy: return
        try:
            self.check_business_config()
            self.save_settings()
        except (DataError, OSError) as error:
            messagebox.showerror('Check business setup', str(error), parent=self.root)
            return
        from .salesflo.reconnect import reconnect
        self.cancel_startup_check()
        config_file = self.config_file.get()
        # A refreshed login can be another account. Never retain an old selection.
        self.rows, self.fetched_dates = [], None
        if self.service:
            self.service.close_salesflo()
            self.service.rows = []
        self.render()
        self.salesflo_label.set('Opening Salesflo sign-in…')
        self.salesflo_badge.set_state('connecting')
        self.connection_task = 'salesflo'
        def done(result):
            label = 'Salesflo connected'
            if result['distributors']: label += ': ' + result['distributors'][0]
            self.salesflo_label.set(label)
            self.salesflo_badge.set_state('connected')
            self.save_settings()
            self.status.set('Salesflo browser session saved. Fetch invoices to check invoice access and review; no imports resumed automatically.')
        self.work(lambda: reconnect(config_file, stop=self.stop, progress=self.report_progress), done, reconnecting=True)

    def connect(self, *, automatic=False):
        if self.busy: return
        self.automatic_connection = automatic
        try:
            self.check_business_config()
            self.save_settings()
            self.close_service()
            self.service = self.service_factory(self.config_file.get(), self.company_file.get().strip(), business_id=self.business_id)
        except (DataError, OSError) as error:
            self.automatic_connection = False
            if automatic:
                self.status.set(str(error))
            else:
                messagebox.showerror('Check business setup', str(error), parent=self.root)
            return
        self.rows, self.fetched_dates = [], None
        self.quickbooks_badge.set_state('connecting')
        self.connection_task = 'quickbooks'
        def done(qb):
            self.company_file.set(qb['company_file'])
            self.company_label.set('QuickBooks company: ' + qb['company']['CompanyName'])
            self.quickbooks_badge.set_state('connected')
            self.save_settings()
            self.status.set('QuickBooks connected. Choose settlement dates, then Fetch invoices.')
        self.work(self.service.connect, done)
        self.status.set('Checking saved QuickBooks company…' if automatic else 'Checking QuickBooks company…')

    def connection_current(self, *, reconnect=False):
        if not self.service or (not self.service.qb and not reconnect):
            messagebox.showinfo('Connect QuickBooks', 'Connect QuickBooks first.', parent=self.root)
            return False
        if (self.company_file.get().strip() != self.service.company_file
                or Path(self.config_file.get()) != self.service.config_file
                or (self.business_id and self.business_id != self.service.business_id)):
            messagebox.showinfo('Connection changed', 'Reconnect after changing the company or session file.', parent=self.root)
            return False
        return True

    def show_timings(self):
        if self.service and not self.busy:
            messagebox.showinfo('Last Salesflo fetch', self.service.metrics.summary(), parent=self.root)

    def fetch(self, *, retry=False):
        if self.busy and self.connection_task == 'fetch':
            self.request_stop()
            return
        if self.busy or not self.connection_current(reconnect=True): return
        try:
            start, end = parse_date(self.start_date.get()), parse_date(self.end_date.get())
            if start > end: raise DataError('From must be on or before To.')
        except DataError as error:
            messagebox.showerror('Check settlement dates', str(error), parent=self.root)
            return
        if retry and self.fetched_dates != (start, end):
            messagebox.showinfo('Settlement dates changed', 'Fetch the new date range first.', parent=self.root)
            return
        action = self.service.retry_failed if retry else self.service.fetch
        self.rows, self.fetched_dates = [], None
        if not retry:
            self.service.rows = []
        self.connection_task = 'fetch'
        self.cancel_startup_check()
        if self.salesflo_badge.connection_state != 'connected': self.salesflo_badge.set_state('connecting')
        self.render()
        def done(rows):
            self.rows, self.fetched_dates = rows, (start, end)
            self.salesflo_label.set('Salesflo connected; invoice access verified.')
            self.salesflo_badge.set_state('connected')
            self.status.set(f'{len(rows)} review entries. QuickBooks will use each loadform’s settlement date.'
                            if rows else 'No Serviced invoices found for these settlement dates.')
            failed = sum(row.retryable for row in rows)
            if failed:
                self.status.set(f'{len(rows)} review entries. {failed} failed reads. Use Retry failed invoices or check Fetch diagnostics.')
        self.work(lambda: action(start, end, self.report_progress, stop=self.stop), done)

    def render(self):
        failed = sum(row.retryable for row in self.rows)
        self.retry_button.configure(state='normal' if failed and self.fetched_dates and not self.busy else 'disabled',
                                    text=f'Retry failed invoices ({failed})' if failed else 'Retry failed invoices')
        metrics = getattr(self.service, 'metrics', None)
        self.timing_button.configure(state='normal' if metrics and metrics.samples and not self.busy else 'disabled')
        focused = self.tree.focus()
        self.tree.delete(*self.tree.get_children())
        selected = []
        for row in self.rows:
            checkbox = '☑' if row.selected else ('☐' if row.status in SELECTABLE else '—')
            amount = f'{decimal_value(row.amount):,.2f}'
            received = f'{row.payment.received:,.2f}' if row.payment else '—'
            outstanding = f'{row.payment.outstanding:,.2f}' if row.payment else '—'
            self.tree.insert('', 'end', iid=row.source.key, values=(checkbox, row.source.invoice_number,
                             row.source.customer_name, date.fromisoformat(row.source.settlement_date).strftime('%d/%m/%Y'), amount,
                             row.route or 'Review', received, outstanding, row.status), tags=(row.status,))
            if row.selected: selected.append(row)
        if focused and self.tree.exists(focused):
            self.tree.selection_set(focused)
            self.tree.focus(focused)
        total = sum((decimal_value(row.amount) for row in selected), Decimal('0'))
        self.summary.set(f'{len(self.rows)} invoices  •  {len(selected)} selected  •  Total {total:,.2f}')
        self.import_button.configure(text=f'Import selected ({len(selected)})', state='normal' if selected and not self.busy else 'disabled')
        self.show_details()

    def focused_row(self):
        key = self.tree.focus()
        return next((row for row in self.rows if row.source.key == key), None)

    def click_row(self, event):
        if self.busy or self.tree.identify_column(event.x) != '#1': return
        key = self.tree.identify_row(event.y)
        row = next((r for r in self.rows if r.source.key == key), None)
        if row and row.status in SELECTABLE:
            row.selected = not row.selected
            self.tree.focus(key)
            self.render()
        return 'break'

    def toggle_focused(self, event=None):
        row = self.focused_row()
        if not self.busy and row and row.status in SELECTABLE:
            row.selected = not row.selected
            self.render()
        return 'break'

    def select_all(self, value):
        if self.busy: return
        for row in self.rows: row.selected = value and row.status in SELECTABLE
        self.render()

    def show_details(self):
        row = self.focused_row()
        text = 'Select an invoice row to review its products, discount, advance tax and any issues.'
        if row:
            text = f'{row.source.invoice_number}  |  {row.source.customer_name}\n{row.status}: {row.reason}\n'
            if row.source.settlement_date:
                text += '\nSettlement / QuickBooks date: ' + date.fromisoformat(row.source.settlement_date).strftime('%d/%m/%Y')
            if not row.members:
                text += '  |  Original invoice date: ' + row.source.created_at
            if row.payment:
                p = row.payment
                text += (f'\nSalesflo ledger: {row.route or "Review"}  |  Total: {p.amount:,.2f}'
                         f'  |  Received: {p.received:,.2f}  |  Outstanding: {p.outstanding:,.2f}')
                if p.reference:
                    text += f'\nCash received: {p.date}  |  Reference: {p.reference}'
            if row.members:
                loads = sorted({bill.source.raw_cells[3] for bill in row.members})
                text += '\nDaily cash  |  Loadforms: ' + ', '.join(loads)
                if row.preview:
                    text += '\nQB customer: ' + row.preview['customer']['quickbooks_customer']['FullName']
                for bill in sorted(row.members, key=lambda b: (b.source.raw_cells[3], b.source.invoice_number)):
                    text += (f'\n{bill.source.raw_cells[3]}  |  {bill.source.invoice_number}  |  {bill.source.customer_name}  |  {bill.source.amount:.2f}'
                             f'  |  Invoice date: {bill.source.created_at}'
                             f'  |  Received: {bill.payment.received:,.2f} on {bill.payment.date}  |  {bill.payment.reference}')
                text += '\n'
            elif row.route:
                text += f"\nLoadform: {row.source.raw_cells[3]}"
            if row.preview:
                for line in row.preview['lines']:
                    name = line['quickbooks_item']['FullName']
                    if line['kind'] == 'rounding':
                        name += ' (settlement rounding)'
                    if line['kind'] == 'advance_tax':
                        name += ' (' + line['category'] + ' ' + line['rate_percent'] + '%)'
                    prefix = (line['quantity'] + ' × ' + line['rate'] + '  ') if line['kind'] == 'product' else ''
                    text += f"\n{name}: {prefix}{line['amount']}"
                text += '\n\nQuickBooks total: ' + row.preview['calculated_total']
                if not row.members: text += '  |  Salesflo printed total: ' + printed_total_raw(row.commercial)
                seen = set()
                for issue in row.preview['issues']:
                    if issue['code'] in ('report_line_sum_difference', 'promotion_total_difference', 'printed_total_difference', 'detail_footer_difference', 'service_item', 'advance_tax_rate_difference', 'compact_rounding_verified'):
                        message = 'Service items do not track inventory.' if issue['code'] == 'service_item' else issue['message']
                        if message not in seen: text += '\n• ' + message; seen.add(message)
            elif row.invoice and row.invoice.details:
                for line in row.invoice.details.lines:
                    text += f'\n{line.sku}  |  {line.quantity_raw} × {line.price_ex_tax_raw}  |  {line.description}'
                if row.commercial:
                    totals = row.commercial['totals']
                    tax = advance_tax_info(row.commercial)
                    tax_text = (f"Advance tax ({tax['category']} {tax['rate_percent']}%): {totals[tax['column']]}"
                                if tax['column'] is not None else 'Advance tax: not shown on source invoice')
                    text += f"\n\nSalesflo gross: {totals['gross amount']}  |  Discount: {totals['total discount']}  |  {tax_text}  |  Printed total: {printed_total_raw(row.commercial)}"
            if row.result and row.result.get('txn_id'):
                text += '\n\nQuickBooks transaction: ' + row.result['txn_id']
        self.details.configure(state='normal')
        self.details.delete('1.0', 'end')
        self.details.insert('1.0', text)
        self.details.configure(state='disabled')

    def map_current(self):
        if self.busy or not self.connection_current(): return
        row = self.focused_row()
        if not row:
            messagebox.showinfo('Choose an invoice', 'Select an invoice row first.', parent=self.root)
            return
        try: choices = self.service.mapping_choices(row)
        except DataError as error:
            messagebox.showerror('Cannot match this invoice', str(error), parent=self.root)
            return
        window = tk.Toplevel(self.root)
        window.title('Match Salesflo customer and items')
        window.geometry('870x' + str(min(740, 200 + len(choices) * 75)))
        window.transient(self.root)
        window.grab_set()
        frame = ttk.Frame(window, padding=20)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='Choose existing QuickBooks records', font=('Segoe UI', 15, 'bold')).pack(anchor='w')
        ttk.Label(frame, text='Review each match, then Save. Suggestions may come from previous successful imports. Products support Service, Inventory Part and Non-inventory Part items. Discount and advance tax also support Non-inventory Part items. No customers or items are created.', wraplength=800).pack(anchor='w', pady=(4, 12))
        scroller = ttk.Frame(frame)
        scroller.pack(fill='both', expand=True)
        canvas = tk.Canvas(scroller, highlightthickness=0, background='#f3f5f9')
        scrollbar = ttk.Scrollbar(scroller, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')
        inner = ttk.Frame(canvas)
        inner_id = canvas.create_window((0, 0), window=inner, anchor='nw')
        inner.bind('<Configure>', lambda event: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(inner_id, width=event.width))
        fields = []
        for choice in choices:
            label = choice['label'] if choice['code'].startswith('@adjustment:') else choice['code'] + ' — ' + choice['label']
            ttk.Label(inner, text=label, wraplength=780).pack(anchor='w', pady=(8, 3))
            records = sorted(choice['records'], key=lambda r: r['FullName'].casefold())
            values = {r['FullName']: r['ListID'] for r in records}
            current = next((r['FullName'] for r in records if r['ListID'] == choice['list_id']), '')
            variable = tk.StringVar(value=current)
            combo = ttk.Combobox(inner, values=list(values), textvariable=variable, state='readonly', width=85)
            combo.pack(fill='x', padx=(0, 15), pady=(0, 6))
            fields.append((choice, variable, values))
        def save():
            values = {}
            for choice, variable, names in fields:
                if variable.get() not in names:
                    messagebox.showerror('Choose a match', 'Select a QuickBooks record for ' + choice['code'], parent=window)
                    return
                values[mapping_key(choice)] = names[variable.get()]
            window.destroy()
            def done(rows):
                self.rows = rows
                self.status.set('Matches saved. Review the ready invoices, then import your selection.')
            self.work(lambda: self.service.save_mappings(row, values), done)
        ttk.Button(frame, text='Save matches', style='Accent.TButton', command=save).pack(side='right', pady=(12, 0))
        ttk.Button(frame, text='Cancel', command=window.destroy).pack(side='right', padx=8, pady=(12, 0))

    def import_selected(self):
        if self.busy or not self.connection_current(): return
        try:
            if (parse_date(self.start_date.get()), parse_date(self.end_date.get())) != self.fetched_dates:
                raise DataError('The date range changed. Fetch invoices again before importing.')
        except DataError as error:
            messagebox.showinfo('Refresh the preview', str(error), parent=self.root)
            return
        selected = [r for r in self.rows if r.selected and r.status in SELECTABLE]
        if not selected: return
        def done(rows):
            self.rows = rows
            counts = {}
            for row in selected: counts[row.status] = counts.get(row.status, 0) + 1
            self.status.set('Import finished. ' + '  •  '.join(f'{count} {status.lower()}' for status, count in counts.items()))
        self.work(lambda: self.service.import_selected(selected, self.report_progress, self.stop), done, importing=True)

    def request_stop(self):
        self.stop.set()
        if self.connection_task == 'fetch':
            self.fetch_button.configure(text='Canceling…', state='disabled')
            self.status.set('Canceling fetch; waiting for the current request to finish…')
            return
        self.stop_button.configure(state='disabled')
        self.status.set('Canceling Salesflo sign-in; the previous saved session will be kept.' if self.operation == 'reconnect'
                        else 'Stopping after the current invoice completes. Its result will be recorded first.')

    def close(self):
        if self.busy:
            messagebox.showinfo('Operation in progress', 'Use Cancel Salesflo connection to finish sign-in first.' if self.operation == 'reconnect'
                                else 'Use Cancel fetch and wait for the current request to finish.' if self.connection_task == 'fetch'
                                else 'Wait for the current operation to finish. During import, use Stop after current invoice.', parent=self.root)
            return
        self.cancel_startup_check()
        self.close_service()
        self.root.destroy()


def main():
    root = tk.Tk()
    root.withdraw()
    try:
        from .migration import initialize_data
        initialize_data()
        App(root)
    except (DataError, OSError, ValueError, sqlite3.Error) as error:
        messagebox.showerror('Saved data needs attention', str(error) if isinstance(error, DataError) else 'Saved data could not be migrated. Original files were kept; check permissions before restarting.', parent=root)
        root.destroy()
        return
    root.deiconify()
    root.mainloop()


if __name__ == '__main__':
    main()
