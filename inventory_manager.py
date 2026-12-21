from __future__ import annotations

import threading
from datetime import datetime
from typing import Dict, List, Optional, Protocol, TypeVar

try:
    import tkinter as tk
    from tkinter import ttk, messagebox
except ImportError:
    # Lets InventoryItem/AdvancedInventoryManager be imported and unit-tested
    # on a Python without Tkinter installed; only building the GUI itself
    # (InventoryApp) requires it.
    tk = None
    ttk = None
    messagebox = None

# Replenishment policy. An auto-reorder buys at least BULK_REORDER_QUANTITY
# units, but always enough to finish REORDER_BUFFER units clear of the item's
# threshold so a restocked item is not immediately flagged as low again.
BULK_REORDER_QUANTITY = 50
REORDER_BUFFER = 10

# CORE LOGIC (OOP Data Structures & Thread-Safe Engine)


class InventoryItem:
    """Represents an encapsulated product with built-in thread safety."""

    def __init__(self, item_id: str, name: str, stock: int, price: float, reorder_threshold: int) -> None:
        """Creates a product, applying the same validation the properties
        enforce on later edits: a blank ID or name, or a negative stock,
        price or threshold, is rejected up front rather than only on the
        next edit."""
        # RLock, not Lock: apply_edits holds this for its whole multi-field
        # update and calls the property setters below while already holding
        # it, which would deadlock on a plain Lock.
        self._lock: threading.RLock = threading.RLock()
        if not item_id or not item_id.strip():
            raise ValueError("Item ID cannot be empty.")
        self._item_id: str = item_id
        self.name = name
        if stock < 0:
            raise ValueError(f"Stock cannot be negative. Got: {stock}")
        self._stock: int = stock
        self.price = price
        self.reorder_threshold = reorder_threshold

    @property
    def item_id(self) -> str:
        """The unique SKU identifying this product; immutable after construction."""
        with self._lock: return self._item_id

    @property
    def name(self) -> str:
        """The product name."""
        with self._lock: return self._name

    @name.setter
    def name(self, new_name: str) -> None:
        """Sets the product name; rejects a blank or whitespace-only value."""
        if not new_name.strip(): raise ValueError("Name cannot be empty.")
        with self._lock: self._name = new_name

    @property
    def stock(self) -> int:
        """The current stock count. Use adjust_stock to change it."""
        with self._lock: return self._stock

    @property
    def price(self) -> float:
        """The unit price."""
        with self._lock: return self._price

    @price.setter
    def price(self, new_price: float) -> None:
        """Sets the unit price; rejects a negative value."""
        if new_price < 0: raise ValueError("Price cannot be negative.")
        with self._lock: self._price = new_price

    @property
    def reorder_threshold(self) -> int:
        """The stock level at or below which the item needs reordering."""
        with self._lock: return self._reorder_threshold

    @reorder_threshold.setter
    def reorder_threshold(self, new_threshold: int) -> None:
        """Sets the reorder threshold; rejects a negative value."""
        if new_threshold < 0: raise ValueError("Threshold cannot be negative.")
        with self._lock: self._reorder_threshold = new_threshold

    def apply_edits(self, name: Optional[str] = None, price: Optional[float] = None,
                     threshold: Optional[int] = None) -> List[str]:
        """Atomically updates whichever of name/price/threshold are given and
        returns a human-readable description of each change applied.

        Holds this item's own lock for the whole operation, so a concurrent
        call on the same item can never read a stale snapshot of the "old"
        values -- without that, a failing concurrent edit's rollback could
        overwrite a field this call already validated and committed.

        All-or-nothing: if a later field fails its validation (e.g. a
        negative price), any earlier field this call already applied is
        rolled back before the error is raised.
        """
        with self._lock:
            old_name, old_price, old_threshold = self.name, self.price, self.reorder_threshold
            changes = []
            try:
                if name is not None:
                    self.name = name
                    changes.append(f"Name: '{old_name}' -> '{name}'")
                if price is not None:
                    self.price = price
                    changes.append(f"Price: ${old_price:.2f} -> ${price:.2f}")
                if threshold is not None:
                    self.reorder_threshold = threshold
                    changes.append(f"Threshold: {old_threshold} -> {threshold}")
            except ValueError:
                self.name = old_name
                self.price = old_price
                self.reorder_threshold = old_threshold
                raise
            return changes

    # --- ALGORITHM 2: Stock Update Algorithm ---
    def adjust_stock(self, amount: int) -> int:
        """Mutates stock safely and returns the updated stock count."""
        with self._lock:
            if self._stock + amount < 0:
                raise ValueError(f"Insufficient stock for '{self._name}'. Requested: {abs(amount)}, Available: {self._stock}")
            self._stock += amount
            return self._stock

    # --- ALGORITHM 3: Reorder Threshold-Checking Algorithm ---
    @property
    def requires_reorder(self) -> bool:
        """Evaluates if the current stock is critically low."""
        with self._lock:
            return self._stock <= self._reorder_threshold


class _ReportRow:
    """Frozen (item_id, name, stock, price) read of one item, captured once
    during generate_scanned_report's linear scan rather than re-read live
    from the item during the merge sort that follows.

    merge_sort_inventory compares the same item's sort field multiple times
    while merging. If those comparisons read the live, mutable item
    directly, a concurrent writer (adjust_stock, auto_reorder, edit_item)
    could change the field between two comparisons of the same item, so the
    result would no longer be consistently sorted by any single value. A
    one-time snapshot up front means every comparison sees the same value
    regardless of what happens to the item afterwards.
    """

    __slots__ = ("item_id", "name", "stock", "price", "item")

    def __init__(self, item: "InventoryItem") -> None:
        self.item_id = item.item_id
        self.name = item.name
        self.stock = item.stock
        self.price = item.price
        self.item = item


class _SortableRow(Protocol):
    """Structural shape merge_sort_inventory's comparisons rely on: an
    InventoryItem and a _ReportRow both satisfy this without either
    needing to inherit from it."""

    item_id: str
    name: str
    stock: int
    price: float


_SortRow = TypeVar("_SortRow", bound=_SortableRow)


class AdvancedInventoryManager:
    """Thread-safe inventory engine using hash map lookup O(1)."""

    def __init__(self) -> None:
        """Creates an empty manager with no items and no audit history."""
        self._inventory: Dict[str, InventoryItem] = {}
        self._global_lock: threading.Lock = threading.Lock()
        self.audit_logs: List[str] = []
        # The audit log gets its own lock rather than reusing _global_lock:
        # several callers append to it while already holding _global_lock, and
        # threading.Lock is not reentrant, so sharing one would deadlock.
        self._log_lock: threading.Lock = threading.Lock()

    def log_event(self, message: str) -> None:
        """Appends a timestamped entry to the audit trail."""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._log_lock:
            self.audit_logs.append(f"[{timestamp}] {message}")

    def add_item(self, item: InventoryItem) -> None:
        """Registers a new item, or adds its stock to an existing SKU."""
        with self._global_lock:
            if item.item_id in self._inventory:
                self._inventory[item.item_id].adjust_stock(item.stock)
                self.log_event(f"RESTOCK: Added {item.stock} units to {item.item_id}.")
            else:
                self._inventory[item.item_id] = item
                self.log_event(f"NEW ITEM: Added {item.name} ({item.item_id}).")

    # --- ALGORITHM 1: Product Searching Algorithm ---
    def get_item(self, item_id: str) -> InventoryItem:
        """O(1) Hash Map Lookup to instantly find an item."""
        with self._global_lock:
            if item_id not in self._inventory:
                raise KeyError(f"Item {item_id} not found.")
            return self._inventory[item_id]

    def edit_item(self, item_id: str, name: Optional[str] = None, price: Optional[float] = None, threshold: Optional[int] = None) -> None:
        """Updates any of the given fields on an item and audits the change.
        Fields left as None are left untouched; if none are given, nothing
        is logged.

        Delegates the actual multi-field update to the item's own
        apply_edits, which applies it atomically under the item's lock, so a
        rejected edit never leaves the item partially mutated and unaudited,
        and a concurrent edit on the same item can't interleave with it.
        """
        item = self.get_item(item_id) # Uses Searching Algorithm
        changes = item.apply_edits(name=name, price=price, threshold=threshold)

        if changes:
            self.log_event(f"EDIT [{item_id}]: {', '.join(changes)}")

    def restock_item(self, item_id: str, quantity: int) -> int:
        """Adds units to an existing item's stock for a manual restock and
        audits the change.

        Centralizes what used to be a GUI-only callback (adjust_stock plus a
        hand-written log entry) so manual restocking is covered by the same
        engine layer -- and the same test coverage -- as add_item, edit_item,
        and record_sale, instead of being the one mutation only reachable
        through Tkinter.

        Returns the item's new stock count. Raises ValueError for a
        non-positive quantity, or KeyError (via get_item) for an unknown SKU.
        """
        if quantity <= 0:
            raise ValueError("Restock quantity must be greater than zero.")
        item = self.get_item(item_id) # Uses Searching Algorithm
        new_stock = item.adjust_stock(quantity) # Uses Stock Update Algorithm
        self.log_event(f"MANUAL RESTOCK: Added {quantity} units to {item_id}.")
        return new_stock

    # --- ALGORITHM 4: Automatic Reorder Algorithm ---
    def auto_reorder(self, item: InventoryItem) -> bool:
        """Automatically purchases stock to replenish depleted inventory.

        Orders whichever is larger: the standard bulk quantity, or however many
        units it takes to clear the item's threshold plus a buffer. A flat
        quantity would leave any item whose threshold exceeds that quantity
        permanently below its reorder point, re-triggering on every sale.

        Re-checks the item under the lock before ordering: two sales racing
        on the same item can both observe it below threshold and both call
        this method, and without the re-check the second call would add a
        full extra bulk order on top of stock the first call already
        replenished.

        Returns whether this call actually placed an order, so a caller that
        raced another reorder on the same item can tell its call was a no-op
        rather than assuming it did the purchasing.
        """
        with self._global_lock:
            if not item.requires_reorder:
                return False
            shortfall = item.reorder_threshold - item.stock
            reorder_amount = max(BULK_REORDER_QUANTITY, shortfall + REORDER_BUFFER)
            item.adjust_stock(reorder_amount)
            self.log_event(f"AUTO-REORDER: System purchased {reorder_amount} units for {item.item_id}.")
            return True

    def record_sale(self, item_id: str, quantity: int) -> bool:
        """Deducts a sale from stock, auto-reordering if it drops to or below
        the threshold. Returns whether this call's auto-reorder actually
        placed an order (not merely whether the item looked low after the
        sale) -- a sale that loses the race to another concurrent reorder on
        the same item reports False, matching the single audit-log entry.

        Raises ValueError for a non-positive quantity: without this guard a
        negative quantity would pass straight through adjust_stock as a
        positive delta, silently increasing stock while logging it as a
        SALE."""
        if quantity <= 0:
            raise ValueError("Sale quantity must be greater than zero.")
        item = self.get_item(item_id) # Uses Searching Algorithm

        new_stock = item.adjust_stock(-quantity) # Uses Stock Update Algorithm
        self.log_event(f"SALE: Sold {quantity} of {item_id}. Remaining: {new_stock}")

        # Uses Reorder Threshold-Checking Algorithm
        if item.requires_reorder:
            return self.auto_reorder(item) # Trigger Automatic Reorder Algorithm

        return False

    # --- ALGORITHM 5: Sorting Algorithm — Merge Sort ---
    def merge_sort_inventory(self, items: List[_SortRow], sort_by: str = "id") -> List[_SortRow]:
        """O(n log n) recursive merge sort implementation.

        Generic over any object exposing item_id/name/stock/price (an
        InventoryItem, or the frozen _ReportRow snapshots generate_scanned_
        report sorts), rather than tied to InventoryItem specifically.
        """
        if len(items) <= 1:
            return items

        mid = len(items) // 2
        left_half = self.merge_sort_inventory(items[:mid], sort_by)
        right_half = self.merge_sort_inventory(items[mid:], sort_by)

        return self._merge(left_half, right_half, sort_by)

    def _merge(self, left: List[_SortRow], right: List[_SortRow], sort_by: str) -> List[_SortRow]:
        sorted_list = []
        i = j = 0

        while i < len(left) and j < len(right):
            # <= (not <) so a tie keeps the left half's item first: left holds
            # the earlier-indexed run, so this is what makes the sort stable.
            if sort_by == "stock":
                condition = left[i].stock <= right[j].stock
            elif sort_by == "price":
                condition = left[i].price <= right[j].price
            elif sort_by == "name":
                condition = left[i].name.lower() <= right[j].name.lower()
            else:
                condition = left[i].item_id <= right[j].item_id

            if condition:
                sorted_list.append(left[i])
                i += 1
            else:
                sorted_list.append(right[j])
                j += 1

        sorted_list.extend(left[i:])
        sorted_list.extend(right[j:])
        return sorted_list

    # --- ALGORITHM 6: Linear Scan Algorithm for Inventory Reports ---
    def generate_scanned_report(self, sort_by: str = "id") -> List[InventoryItem]:
        """O(n) linear scan to extract data, followed by O(n log n) Merge Sort.

        Each item's sort-relevant fields are captured once into a
        _ReportRow during the scan, so the merge sort that follows compares
        frozen snapshots instead of re-reading the live item -- see
        _ReportRow for why that matters under concurrent writers.
        """
        with self._global_lock:
            # Linear scan extracting all values from the hash map
            rows = [_ReportRow(item) for item in self._inventory.values()]

        sorted_rows = self.merge_sort_inventory(rows, sort_by)
        return [row.item for row in sorted_rows]


# GUI APPLICATION (Tkinter Frontend)


class InventoryApp(tk.Tk if tk is not None else object):
    def __init__(self) -> None:
        """Builds the window, the engine, and loads the sample catalogue."""
        super().__init__()
        self.title("502IT Problem 4: Enterprise Inventory Manager")
        self.geometry("1024x720")
        self.minsize(900, 650)
        self.configure(padx=10, pady=10)

        self.manager = AdvancedInventoryManager()
        self.current_sort = "id"
        self._build_layout()
        self._seed_sample_data()

    def _build_layout(self) -> None:
        left_panel = ttk.Frame(self, width=320)
        left_panel.pack(side="left", fill="y", padx=(0, 15))

        right_panel = ttk.Frame(self)
        right_panel.pack(side="right", fill="both", expand=True)

        self._build_form_panel(left_panel)
        self._build_table_panel(right_panel)

    def _build_form_panel(self, parent: ttk.Frame) -> None:
        # 1. Add Item Box
        form_frame = ttk.LabelFrame(parent, text=" Add / Register Item ", padding=15)
        form_frame.pack(fill="x", pady=(0, 15))

        self.var_id = tk.StringVar()
        self.var_name = tk.StringVar()
        self.var_stock = tk.StringVar(value="10")
        self.var_price = tk.StringVar(value="99.99")
        self.var_threshold = tk.StringVar(value="5")

        self._labeled_entry(form_frame, "Item ID (SKU):", self.var_id, 0)
        self._labeled_entry(form_frame, "Item Name:", self.var_name, 1)
        self._labeled_entry(form_frame, "Stock Quantity:", self.var_stock, 2)
        self._labeled_entry(form_frame, "Price ($):", self.var_price, 3)
        self._labeled_entry(form_frame, "Min Threshold:", self.var_threshold, 4)

        ttk.Button(form_frame, text="+ Add Item to Inventory", command=self._add_item).grid(row=5, column=0, columnspan=2, pady=(12, 0), sticky="ew")

        # 2. Transaction Box
        trans_frame = ttk.LabelFrame(parent, text=" Stock Operations ", padding=15)
        trans_frame.pack(fill="x", pady=(0, 15))

        self.var_op_qty = tk.StringVar(value="1")

        ttk.Label(trans_frame, text="Units Quantity:").grid(row=0, column=0, sticky="w")
        ttk.Entry(trans_frame, textvariable=self.var_op_qty, width=14).grid(row=0, column=1, pady=2, sticky="e")

        btn_row = ttk.Frame(trans_frame)
        btn_row.grid(row=1, column=0, columnspan=2, pady=(10, 0), sticky="ew")
        ttk.Button(btn_row, text="🛒 Record Sale", command=self._record_sale).pack(side="left", expand=True, fill="x", padx=(0, 5))
        ttk.Button(btn_row, text="📦 Manual Restock", command=self._restock_item).pack(side="right", expand=True, fill="x", padx=(5, 0))

        # 3. Edit Selected Item Box
        edit_frame = ttk.LabelFrame(parent, text=" Quick Edit Selected ", padding=15)
        edit_frame.pack(fill="x")

        self.var_edit_price = tk.StringVar()
        self.var_edit_threshold = tk.StringVar()

        self._labeled_entry(edit_frame, "New Price ($):", self.var_edit_price, 0)
        self._labeled_entry(edit_frame, "New Threshold:", self.var_edit_threshold, 1)

        ttk.Button(edit_frame, text="✏️ Apply Edits", command=self._apply_edits).grid(row=2, column=0, columnspan=2, pady=(12, 0), sticky="ew")

    def _labeled_entry(self, parent: ttk.Frame, label_text: str, variable: tk.StringVar, row: int) -> None:
        ttk.Label(parent, text=label_text).grid(row=row, column=0, sticky="w", pady=4)
        ttk.Entry(parent, textvariable=variable, width=18).grid(row=row, column=1, sticky="e", pady=4)

    def _build_table_panel(self, parent: ttk.Frame) -> None:
        table_frame = ttk.LabelFrame(parent, text=" Current Inventory Records ", padding=10)
        table_frame.pack(fill="both", expand=True)

        # Merge Sort Controller
        sort_frame = ttk.Frame(table_frame)
        sort_frame.pack(fill="x", pady=(0, 5))
        ttk.Label(sort_frame, text="Merge Sort By: ").pack(side="left")

        self.var_sort = tk.StringVar(value="id")
        sort_cb = ttk.Combobox(sort_frame, textvariable=self.var_sort, values=["id", "name", "stock", "price"], state="readonly", width=10)
        sort_cb.pack(side="left")
        sort_cb.bind("<<ComboboxSelected>>", self._on_sort_change)

        columns = ("id", "name", "stock", "price", "threshold", "status")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=12)

        headers = {"id": "Item ID", "name": "Name", "stock": "Stock", "price": "Price", "threshold": "Reorder Min", "status": "Health Status"}
        widths = {"id": 80, "name": 160, "stock": 60, "price": 70, "threshold": 90, "status": 140}

        for col in columns:
            self.tree.heading(col, text=headers[col])
            self.tree.column(col, width=widths[col], anchor="center")

        scrollbar = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscroll=scrollbar.set)

        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select_item)

        log_frame = ttk.LabelFrame(parent, text=" System Audit Trail Logs ", padding=10)
        log_frame.pack(fill="x", pady=(15, 0))

        self.txt_logs = tk.Text(log_frame, height=10, font=("Consolas", 10), bg="#1e1e1e", fg="#4af626", padx=5, pady=5)
        self.txt_logs.pack(fill="both", expand=True)

    def _on_sort_change(self, event: "tk.Event[tk.Misc]") -> None:
        self.current_sort = self.var_sort.get()
        self._refresh_ui()

    def _refresh_ui(self) -> None:
        for row in self.tree.get_children():
            self.tree.delete(row)

        # Triggers Linear Scan Algorithm, followed by Merge Sort Algorithm
        sorted_items = self.manager.generate_scanned_report(sort_by=self.current_sort)

        for item in sorted_items:
            # requires_reorder just means "at or below threshold right now", not
            # "an auto-reorder already ran" -- auto_reorder() always leaves stock
            # clear of the threshold, so a flagged row here has never actually
            # been auto-reordered (e.g. a freshly seeded or edited item).
            status = "⚠️ LOW STOCK" if item.requires_reorder else "✅ OK"
            # The SKU doubles as the row's iid, so selection handlers can look the
            # item up in the model instead of parsing formatted display text back.
            self.tree.insert("", "end", iid=item.item_id, values=(
                item.item_id, item.name, item.stock, f"${item.price:.2f}", item.reorder_threshold, status
            ))

        self.txt_logs.delete("1.0", tk.END)
        for log in self.manager.audit_logs:
            self.txt_logs.insert(tk.END, log + "\n")
        self.txt_logs.see(tk.END)

    def _seed_sample_data(self) -> None:
        self.manager.add_item(InventoryItem("SRVC-01", "Enterprise Server", 10, 2499.99, 3))
        self.manager.add_item(InventoryItem("SWCH-02", "Network Switch", 25, 450.00, 8))
        self.manager.add_item(InventoryItem("CABL-03", "Cat6 Cable (10m)", 5, 15.00, 10))
        self._refresh_ui()

    def _selected_item_id(self) -> Optional[str]:
        """The SKU of the highlighted row, or None with a warning if nothing is selected."""
        selected = self.tree.selection()
        if not selected:
            messagebox.showwarning("Selection Error", "Please select an item from the table.")
            return None
        return selected[0]      # the iid is the SKU

    def _on_select_item(self, _event: "tk.Event[tk.Misc]") -> None:
        selected = self.tree.selection()
        if not selected:
            return
        try:
            item = self.manager.get_item(selected[0])
        except KeyError:
            return
        self.var_edit_price.set(f"{item.price:.2f}")
        self.var_edit_threshold.set(str(item.reorder_threshold))

    def _add_item(self) -> None:
        try:
            item_id = self.var_id.get().strip()
            name = self.var_name.get().strip()
            stock = int(self.var_stock.get())
            price = float(self.var_price.get())
            threshold = int(self.var_threshold.get())

            if not item_id or not name:
                raise ValueError("ID and Name fields cannot be blank.")

            self.manager.add_item(InventoryItem(item_id, name, stock, price, threshold))
            self._refresh_ui()
            self.var_id.set("")
            self.var_name.set("")
        except ValueError as e:
            messagebox.showerror("Input Error", str(e))

    def _record_sale(self) -> None:
        item_id = self._selected_item_id()
        if item_id is None:
            return

        try:
            qty = int(self.var_op_qty.get())
            if qty <= 0: raise ValueError("Quantity must be greater than zero.")

            auto_reordered = self.manager.record_sale(item_id, qty)
            self._refresh_ui()

            if auto_reordered:
                messagebox.showinfo("Auto Reorder Triggered", f"Stock for [{item_id}] breached threshold.\nAutomatic replenishment algorithm executed.")
        except (ValueError, KeyError) as e:
            messagebox.showerror("Sale Error", str(e))

    def _restock_item(self) -> None:
        item_id = self._selected_item_id()
        if item_id is None:
            return

        try:
            qty = int(self.var_op_qty.get())
            self.manager.restock_item(item_id, qty)
            self._refresh_ui()
        except (ValueError, KeyError) as e:
            messagebox.showerror("Restock Error", str(e))

    def _apply_edits(self) -> None:
        item_id = self._selected_item_id()
        if item_id is None:
            return

        try:
            price_val = float(self.var_edit_price.get()) if self.var_edit_price.get() else None
            thresh_val = int(self.var_edit_threshold.get()) if self.var_edit_threshold.get() else None

            self.manager.edit_item(item_id, price=price_val, threshold=thresh_val)
            self._refresh_ui()
        except (ValueError, KeyError) as e:
            messagebox.showerror("Edit Error", str(e))


if __name__ == "__main__":
    app = InventoryApp()
    app.mainloop()
