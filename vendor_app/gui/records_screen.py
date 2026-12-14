"""Directly-editable master-data screen, shared by both masters.

One screen serves the vendor master and the equipment master: a full-width
editable grid, a live filter, unlimited file/paste import behind a progress
dialog, and export. Double-click any editable cell to change it in place;
every commit goes through the store, so validation and the change log apply
exactly as they do everywhere else.
"""

from datetime import datetime
from tkinter import filedialog, messagebox

import customtkinter as ctk

from vendor_app.gui import theme
from vendor_app.gui.editable_table import EditableTable
from vendor_app.gui.loading import run_with_loading
from vendor_app.gui.paste_dialog import PasteRowsDialog
from vendor_app.gui.toast import notify
from vendor_app.gui.util import debounce
from vendor_app.gui.style import ROW_HEIGHT_CHOICES, ROW_HEIGHT_DEFAULT
from vendor_app.gui.widgets import card, danger_button, pill, primary_button, secondary_button


class RecordsScreen(ctk.CTkFrame):
    """Configured by the subclass/caller through these hooks:

    columns/headers/widths  the grid's shape
    editable_keys           which columns may be edited in place
    fetch()                 -> list of record dicts, already filtered
    row_values(record, i)   -> the row's cell values
    row_id(record)          -> stable id for the row
    commit(row_id, key, v)  -> error message or None
    import_rows(rows, prog) -> {"added","updated","errors",...}
    export(records, path)
    """

    TITLE = "Records"
    SUBTITLE = ""
    IMPORT_LABEL = "Import from File..."
    EXPORT_PREFIX = "Export"
    paste_keys = ()
    paste_labels = {}
    paste_note = ""

    DOUBLE_CLICK_EDITS = True

    # Screens that set this get a "Multiple Delete" button: it puts a tick-box
    # column in front of the grid, so rows can be ticked one by one (or all at
    # once from the header box) and deleted together.
    MULTI_DELETE = False
    CHECK_GRID_HINT = (
        "Multiple delete: click the boxes to tick the rows to delete  •  the header "
        "box ticks every row shown  •  Space ticks the selected rows  •  "
        "only rows visible under the current search are deleted"
    )

    # What the strip under the toolbar tells the user the grid does. Screens
    # that open a record dialog on double-click override it.
    GRID_HINT = (
        "Double-click a cell to edit it in place  •  Enter commits, Esc cancels, "
        "Tab moves on  •  Arrow keys move the selected cell  •  Ctrl+C copies"
    )
    RECORD_GRID_HINT = (
        "Double-click a row to open the full record  •  Arrow keys walk the grid, "
        "Home/End jump to the first/last column  •  Ctrl+C copies the cell or rows  •  "
        "Enter or F2 edits the selected cell in place"
    )

    def __init__(self, master, columns, headers, widths, editable_keys=(), on_data_changed=None):
        super().__init__(master, fg_color=theme.BG_SURFACE)
        self.columns = columns
        self.headers = headers
        self.widths = widths
        self.editable_keys = set(editable_keys)
        if not self.DOUBLE_CLICK_EDITS:
            self.GRID_HINT = self.RECORD_GRID_HINT
        self.on_data_changed = on_data_changed
        self._sort_key = None
        self._sort_desc = False
        self._rows = {}
        self._check_mode = False
        self._build()
        self.refresh()

    # -------------------------------------------------------------- hooks --
    def fetch(self, query): raise NotImplementedError
    def row_values(self, record, index): raise NotImplementedError
    def row_id(self, record): raise NotImplementedError
    def row_status(self, record): return None
    def commit(self, row_id, key, value): return None
    def import_rows(self, rows, progress=None): raise NotImplementedError
    def read_file(self, path): raise NotImplementedError
    def export(self, records, path): raise NotImplementedError
    def delete_record(self, record): return False
    def extra_actions(self, parent): pass
    def extra_view_controls(self, parent): pass
    def on_row_double_click(self, row_id, column_key): pass
    def is_row_locked(self, row_id): return False

    # -------------------------------------------------------------- build --
    def _build(self):
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=20, pady=(16, 10))
        # grid, not pack: packing the title block first lets it claim its full
        # requested width, and a long subtitle then pushes the action buttons
        # off the right edge. A reserved column cannot be squeezed.
        header.grid_columnconfigure(0, weight=1)
        header.grid_columnconfigure(1, weight=0)

        left = ctk.CTkFrame(header, fg_color="transparent")
        left.grid(row=0, column=0, sticky="ew")
        ctk.CTkLabel(
            left, text=self.TITLE, font=theme.h1_font(), text_color=theme.TEXT_PRIMARY
        ).pack(anchor="w")
        self._subtitle = ctk.CTkLabel(
            left, text=self.SUBTITLE, font=theme.small_font(),
            text_color=theme.TEXT_SECONDARY, anchor="w", justify="left",
        )
        self._subtitle.pack(anchor="w", pady=(2, 0), fill="x")
        # Wrap to whatever room the title block actually has, so a long
        # subtitle grows downwards instead of sideways.
        left.bind(
            "<Configure>",
            lambda e: self._subtitle.configure(wraplength=max(280, e.width - 8)),
        )

        actions = ctk.CTkFrame(header, fg_color="transparent")
        actions.grid(row=0, column=1, sticky="e", padx=(12, 0))
        primary_button(actions, self.IMPORT_LABEL, self.import_from_file, width=170).pack(
            side="left", padx=(0, 8)
        )
        if self.paste_keys:
            secondary_button(actions, "Paste Rows", self.paste_rows, width=130).pack(
                side="left", padx=(0, 8)
            )
        secondary_button(
            actions, f"{self.EXPORT_PREFIX} (.xlsx)", self.export_all, width=150
        ).pack(side="left")

        # Search on the left, buttons on the right, in two grid columns: the
        # buttons keep theirs and the search box gives way. Packing them side
        # by side let a fixed-width search box claim the room first, and at
        # 125% or 150% display scaling the last buttons on the right were
        # squeezed to a single pixel - drawn, but invisible and unclickable.
        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.pack(fill="x", padx=20, pady=(0, 8))
        toolbar.grid_columnconfigure(0, weight=1)
        toolbar.grid_columnconfigure(1, weight=0)

        search_block = ctk.CTkFrame(toolbar, fg_color="transparent")
        search_block.grid(row=0, column=0, sticky="ew")
        ctk.CTkLabel(
            search_block, text="Search:", font=theme.small_font(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(side="left", padx=(0, 8))
        self.search_var = ctk.StringVar()
        self.search_var.trace_add(
            "write", lambda *a: debounce(self, "_search_after", 200, self.refresh)
        )
        # The count is packed before the search box, so the box is what gives
        # room back on a narrow screen - packed after it, the count was the
        # one squeezed, and read "reco" on the Equipment Records screen.
        self.count_pill = pill(search_block, "0 records")
        self.count_pill.pack(side="right", padx=12)
        # Elastic: wide on a wide screen, and able to give room back on a
        # narrow one rather than pushing the buttons off the edge.
        ctk.CTkEntry(
            search_block, textvariable=self.search_var, width=120, height=32,
            placeholder_text="Filter records...",
            fg_color=theme.BG_INPUT, border_color=theme.BG_INPUT_BORDER,
        ).pack(side="left", fill="x", expand=True)

        right_actions = ctk.CTkFrame(toolbar, fg_color="transparent")
        right_actions.grid(row=0, column=1, sticky="e", padx=(12, 0))
        self._delete_area = ctk.CTkFrame(right_actions, fg_color="transparent")
        self._delete_area.pack(side="left", padx=(8, 0))
        self._build_delete_area()
        self.extra_actions(right_actions)
        self._wrap_toolbar(toolbar, search_block, right_actions)

        # The hint and the view controls share a row, with the controls in a
        # reserved grid column so a long hint can never push them off-screen.
        hint_row = ctk.CTkFrame(self, fg_color="transparent")
        hint_row.pack(fill="x", padx=20, pady=(0, 6))
        hint_row.grid_columnconfigure(0, weight=1)
        hint_row.grid_columnconfigure(1, weight=0)
        self._hint = ctk.CTkLabel(
            hint_row, text=self.GRID_HINT, font=theme.font(10),
            text_color=theme.TEXT_MUTED, anchor="w", justify="left",
        )
        self._hint.grid(row=0, column=0, sticky="w")

        view = ctk.CTkFrame(hint_row, fg_color="transparent")
        view.grid(row=0, column=1, sticky="e", padx=(12, 0))
        # The controls keep their column; the hint wraps into whatever is left
        # rather than being cut off mid-sentence on a narrow screen.
        hint_row.bind(
            "<Configure>",
            lambda e, v=view: self._hint.configure(
                wraplength=max(240, e.width - v.winfo_width() - 24)
            ),
        )
        self.extra_view_controls(view)
        ctk.CTkLabel(
            view, text="Row height:", font=theme.font(10), text_color=theme.TEXT_MUTED,
        ).pack(side="left", padx=(0, 6))
        self.row_height_var = ctk.StringVar(value=ROW_HEIGHT_DEFAULT)
        ctk.CTkOptionMenu(
            view, variable=self.row_height_var,
            values=[name for name, _px in ROW_HEIGHT_CHOICES],
            command=self._on_row_height, width=120, height=26,
            fg_color=theme.BG_INPUT, button_color=theme.BG_CARD_ALT,
            button_hover_color=theme.BG_HOVER, dropdown_fg_color=theme.BG_CARD_ALT,
            font=theme.font(10), dropdown_font=theme.font(10),
        ).pack(side="left")

        self._grid_wrap = card(self, fg_color=theme.BG_CARD)
        self._grid_wrap.pack(fill="both", expand=True, padx=20, pady=(0, 16))
        self._grid_wrap.grid_rowconfigure(0, weight=1)
        self._grid_wrap.grid_columnconfigure(0, weight=1)
        self._build_table()

    @staticmethod
    def _wrap_toolbar(toolbar, search_block, actions):
        """Move the buttons under the search box when one line cannot hold both.

        A screen with many actions - Equipment Records has six buttons and a
        fleet dropdown - leaves no room for the search box and its record
        count at 125% scaling on a 14" laptop, and the count was squeezed to
        "reco". One line is kept whenever it fits; only a toolbar genuinely
        too narrow takes a second line, and it goes back as soon as it can.
        """
        state = {"wrapped": False}

        def fits(width):
            needed = sum(child.winfo_reqwidth() for child in search_block.winfo_children())
            return width >= needed + 40 + actions.winfo_reqwidth()

        def place(_event=None):
            width = toolbar.winfo_width()
            if width <= 1:
                return
            wrap = not fits(width)
            if wrap == state["wrapped"]:
                return
            state["wrapped"] = wrap
            if wrap:
                search_block.grid_configure(columnspan=2)
                actions.grid_configure(row=1, column=0, columnspan=2, sticky="e",
                                       padx=(0, 0), pady=(8, 0))
            else:
                search_block.grid_configure(columnspan=1)
                actions.grid_configure(row=0, column=1, columnspan=1, sticky="e",
                                       padx=(12, 0), pady=(0, 0))

        toolbar.bind("<Configure>", place, add="+")

    def _build_delete_area(self):
        """The delete buttons, which change with the multiple-delete mode."""
        for child in self._delete_area.winfo_children():
            child.destroy()
        self._delete_checked_btn = None
        if self._check_mode:
            self._delete_checked_btn = danger_button(
                self._delete_area, "Delete Checked (0)", self.delete_checked, width=170,
            )
            self._delete_checked_btn.pack(side="left", padx=(0, 8))
            secondary_button(
                self._delete_area, "Cancel", self.exit_multi_delete, width=90,
            ).pack(side="left", padx=(0, 8))
            return
        danger_button(
            self._delete_area, "Delete Selected", self.delete_selected, width=150,
        ).pack(side="left", padx=(0, 8))
        if self.MULTI_DELETE:
            secondary_button(
                self._delete_area, "Multiple Delete", self.enter_multi_delete, width=140,
            ).pack(side="left", padx=(0, 8))

    def _build_table(self):
        self.table = EditableTable(
            self._grid_wrap, self.columns, self.headers, self.widths,
            editable=self.editable_keys, on_edit=self._on_edit, on_sort=self._on_sort,
            double_click_edits=self.DOUBLE_CLICK_EDITS,
            on_double_click=self.on_row_double_click,
            is_row_locked=self.is_row_locked,
            checkable=self._check_mode, on_check_change=self._on_check_change,
        )
        self.table.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
        self.table.set_row_height(self._row_height_pixels())

    def _row_height_pixels(self):
        choice = self.row_height_var.get() if hasattr(self, "row_height_var") else None
        return dict(ROW_HEIGHT_CHOICES).get(choice, dict(ROW_HEIGHT_CHOICES)[ROW_HEIGHT_DEFAULT])

    def _on_row_height(self, *_args):
        self.table.set_row_height(self._row_height_pixels())

    def set_columns(self, columns, headers=None, widths=None):
        """Swap the grid's column set, keeping the current search and sort.

        The Treeview's columns are fixed at construction, so the grid is
        rebuilt rather than reconfigured - which is also why the row-height
        choice is re-applied here instead of being left on the old widget.
        """
        self.columns = list(columns)
        if headers is not None:
            self.headers = headers
        if widths is not None:
            self.widths = widths
        if self._sort_key not in self.columns:
            self._sort_key, self._sort_desc = None, False
        self.table.destroy()
        self._build_table()
        self.refresh()

    # ------------------------------------------------------------ refresh --
    def _on_sort(self, key):
        if key == "sr_no":
            return
        if self._sort_key == key:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_key, self._sort_desc = key, False
        self.refresh()

    def refresh(self):
        if not hasattr(self, "table"):
            return
        records = self.fetch(self.search_var.get())
        if self._sort_key:
            records = sorted(
                records, key=lambda r: str(r.get(self._sort_key, "")).lower(),
                reverse=self._sort_desc,
            )

        self.table.clear()
        self._rows = {}
        for index, record in enumerate(records, start=1):
            row_id = self.table.add_row(
                index - 1, self.row_values(record, index),
                iid=self.row_id(record), status=self.row_status(record),
            )
            self._rows[row_id] = record
        self.table.set_headings(self._sort_key, self._sort_desc)
        self.table.refresh_check_header()
        if self._check_mode:
            self._on_check_change(len(self.table.checked_ids()))
        self.count_pill.configure(
            text=f"  {len(records):,} record{'s' if len(records) != 1 else ''}  "
        )

    def _on_edit(self, row_id, key, value):
        error = self.commit(row_id, key, value)
        if error:
            return error
        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()
        return None

    # ------------------------------------------------------------ import --
    def import_from_file(self):
        path = filedialog.askopenfilename(
            title="Import from File",
            filetypes=[("Spreadsheet files", "*.xlsx *.xls *.csv *.tsv"), ("All files", "*.*")],
        )
        if not path:
            return

        def work(report):
            report(message=f"Reading {path.rsplit('/', 1)[-1]}...")
            rows = self.read_file(path)
            if not rows:
                return {"added": 0, "updated": 0, "errors": [], "empty": True}
            report(0, len(rows), f"Importing {len(rows):,} row(s)...")
            return self.import_rows(
                rows, progress=lambda done, total: report(done, total),
            )

        run_with_loading(
            self, "Importing data", work, on_done=self._after_import,
            subtitle="Reading the file. The window stays responsive - please wait.",
        )

    def paste_rows(self):
        PasteRowsDialog(
            self, f"Paste {self.TITLE} Rows", list(self.paste_keys), self.paste_labels,
            self._apply_pasted, note=self.paste_note,
        )

    def _apply_pasted(self, rows):
        if not rows:
            return

        def work(report):
            report(0, len(rows), f"Importing {len(rows):,} pasted row(s)...")
            return self.import_rows(rows, progress=lambda d, t: report(d, t))

        run_with_loading(
            self, "Importing pasted rows", work, on_done=self._after_import,
            subtitle="Applying your pasted rows...",
        )

    def _after_import(self, result, error):
        if error is not None:
            messagebox.showerror("Import Failed", f"Could not import that data:\n{error}")
            return
        if result is None:
            return
        if result.get("empty"):
            messagebox.showwarning("No Rows Found", "No recognizable rows were found.")
            return

        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()

        summary = f"Added: {result['added']:,}  •  Updated: {result['updated']:,}"
        if result.get("vendors_created"):
            summary += f"  •  {result['vendors_created']:,} vendor(s) auto-created"
        if result["errors"]:
            lines = "\n".join(f"Row {i}: {err}" for i, err in result["errors"][:15])
            more = len(result["errors"]) - 15
            if more > 0:
                lines += f"\n...and {more:,} more"
            messagebox.showwarning(
                "Imported with Errors",
                f"{summary}\n\nRows skipped ({len(result['errors']):,}):\n{lines}",
            )
        else:
            notify(self, summary)

    # ------------------------------------------------------------ actions --
    def delete_selected(self):
        ids = self.table.selected_ids()
        if not ids:
            messagebox.showinfo("Select a Row", "Select one or more rows first.")
            return
        if not messagebox.askyesno(
            "Delete Records",
            f"Permanently delete {len(ids)} record(s)?\n\nThis cannot be undone.",
        ):
            return
        removed = sum(1 for row_id in ids if self.delete_record(self._rows.get(row_id)))
        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()
        notify(self, f"{removed} record(s) deleted.", kind="error")

    # ---------------------------------------------------- multiple delete --
    def enter_multi_delete(self):
        self._set_check_mode(True)

    def exit_multi_delete(self):
        self._set_check_mode(False)

    def _set_check_mode(self, on):
        if self._check_mode == on:
            return
        self._check_mode = on
        # The Treeview's columns are fixed when it is made, so the tick-box
        # column comes and goes with a rebuilt grid.
        self.table.destroy()
        self._build_table()
        self._build_delete_area()
        self._hint.configure(text=self.CHECK_GRID_HINT if on else self.GRID_HINT)
        self.refresh()

    def _on_check_change(self, count):
        if self._delete_checked_btn is not None:
            self._delete_checked_btn.configure(text=f"Delete Checked ({count:,})")

    def delete_checked(self):
        ids = self.table.checked_ids()
        if not ids:
            messagebox.showinfo(
                "Tick Rows First",
                "Tick the box in front of each row you want to delete,\n"
                "or tick the header box to select every row shown.",
            )
            return
        if not messagebox.askyesno(
            "Delete Records",
            f"Permanently delete {len(ids):,} checked record(s)?\n\nThis cannot be undone.",
        ):
            return

        records = [self._rows.get(row_id) for row_id in ids]

        def work(report):
            removed = 0
            for done, record in enumerate(records, start=1):
                if self.delete_record(record):
                    removed += 1
                if done % 25 == 0 or done == len(records):
                    report(done, len(records))
            return removed

        def done(removed, error):
            self.exit_multi_delete()
            self.refresh()
            if self.on_data_changed:
                self.on_data_changed()
            if error is not None:
                messagebox.showerror("Delete Failed", f"Could not delete every record:\n{error}")
                return
            notify(self, f"{removed:,} record(s) deleted.", kind="error")

        if len(records) <= 50:
            try:
                done(work(lambda *a, **k: None), None)
            except Exception as exc:
                done(0, exc)
            return
        run_with_loading(
            self, "Deleting records", work, on_done=done,
            subtitle=f"Deleting {len(records):,} record(s)...",
        )

    def export_all(self):
        records = self.fetch(self.search_var.get())
        if not records:
            messagebox.showwarning("No Data", "There is nothing to export.")
            return
        default = f"{self.TITLE.replace(' ', '_')}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        path = filedialog.asksaveasfilename(
            defaultextension=".xlsx", initialfile=default,
            filetypes=[("Excel Workbook", "*.xlsx")],
        )
        if not path:
            return

        def work(report):
            report(message=f"Writing {len(records):,} row(s)...")
            self.export(records, path)
            return {"path": path}

        run_with_loading(
            self, "Exporting", work,
            on_done=lambda result, error: (
                messagebox.showerror("Export Failed", str(error)) if error
                else notify(self, f"{len(records):,} row(s) exported to:\n{path}")
            ),
            subtitle="Building the spreadsheet...",
        )
