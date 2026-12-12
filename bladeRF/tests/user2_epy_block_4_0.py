import pmt
from gnuradio import gr
from PyQt5 import QtWidgets, QtCore, QtGui
import sys
import json
import os
from datetime import datetime

class comm_gui(gr.basic_block):
    """
    PyQt5-based Messaging App GUI for GNU Radio
    -------------------------------------------
    Modern chat-style interface with contact management

    Inputs:
    1) status_in: Status (1 byte: 0=error, 1=success)
    2) msg_in: Received message

    Outputs:
    1) addr_out: 2-byte destination address
    2) msg_out: Message to send
    """

    def __init__(self):
        gr.basic_block.__init__(self,
            name="comm_gui",
            in_sig=None,
            out_sig=None)

        # Register ports
        self.message_port_register_in(pmt.intern("status_in"))
        self.message_port_register_in(pmt.intern("msg_in"))
        self.message_port_register_out(pmt.intern("addr_out"))
        self.message_port_register_out(pmt.intern("msg_out"))

        # Bind handlers
        self.set_msg_handler(pmt.intern("status_in"), self.handle_status)
        self.set_msg_handler(pmt.intern("msg_in"), self.handle_message)

        # Create GUI
        self.app = QtWidgets.QApplication.instance()
        if self.app is None:
            self.app = QtWidgets.QApplication(sys.argv)

        self.window = MessagingWindow(self)
        self.window.show()

    def handle_status(self, msg):
        """Handle status input"""
        if pmt.is_pair(msg):
            data = pmt.cdr(msg)
            data_list = pmt.u8vector_elements(data)
            if data_list:
                status = data_list[0] == 1
                QtCore.QMetaObject.invokeMethod(
                    self.window,
                    "update_status",
                    QtCore.Qt.QueuedConnection,
                    QtCore.Q_ARG(bool, status)
                )

    def handle_message(self, msg):
        """Handle received message"""
        if pmt.is_pair(msg):
            data = pmt.cdr(msg)
            data_list = pmt.u8vector_elements(data)
            packet_bytes = bytes(data_list)

            if len(packet_bytes) >= 2:
                addr_hex = packet_bytes[0:2].hex().upper()
                message = packet_bytes[2:].decode('utf-8', errors='replace')
                QtCore.QMetaObject.invokeMethod(
                    self.window,
                    "receive_message",
                    QtCore.Qt.QueuedConnection,
                    QtCore.Q_ARG(str, addr_hex),
                    QtCore.Q_ARG(str, message)
                )

    def send_message(self, addr_str, message):
        """Send message from GUI"""
        try:
            # Output address
            addr_bytes = bytes.fromhex(addr_str)
            addr_pmt = pmt.cons(
                pmt.PMT_NIL,
                pmt.init_u8vector(len(addr_bytes), list(addr_bytes))
            )
            self.message_port_pub(pmt.intern("addr_out"), addr_pmt)

            # Output message
            msg_bytes = message.encode('utf-8')
            msg_pmt = pmt.cons(
                pmt.PMT_NIL,
                pmt.init_u8vector(len(msg_bytes), list(msg_bytes))
            )
            self.message_port_pub(pmt.intern("msg_out"), msg_pmt)

            return True
        except Exception as e:
            print(f"[Error] {e}")
            return False

    def work(self, input_items, output_items):
        return 0


class Contact:
    """Contact data class"""
    def __init__(self, name, address, color="#4A90E2"):
        self.name = name
        self.address = address.upper()
        self.color = color
        self.unread_count = 0
        self.last_message_time = None
        self.button_widget = None
        self.badge_widget = None
        self.avatar_widget = None


class ToastNotification(QtWidgets.QWidget):
    """Toast notification widget"""
    def __init__(self, message, parent=None, duration=3000):
        super().__init__(parent)

        # Set window flags with error handling
        try:
            flags = QtCore.Qt.FramelessWindowHint | QtCore.Qt.Tool
            if hasattr(QtCore.Qt, 'StaysOnTopHint'):
                flags |= QtCore.Qt.StaysOnTopHint
            self.setWindowFlags(flags)
            self.setAttribute(QtCore.Qt.WA_TranslucentBackground)
        except Exception:
            pass

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        label = QtWidgets.QLabel(message)
        label.setAlignment(QtCore.Qt.AlignCenter)
        label.setStyleSheet("""
            QLabel {
                background-color: #2C3E50;
                color: white;
                padding: 12px 24px;
                border-radius: 6px;
                font-size: 13px;
                font-weight: bold;
            }
        """)
        layout.addWidget(label)

        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self.close_toast)
        self.timer.setSingleShot(True)
        self.timer.start(duration)

    def close_toast(self):
        """Close toast notification safely"""
        try:
            self.close()
            self.deleteLater()
        except:
            pass

    def showNotification(self):
        """Show notification at bottom center"""
        try:
            screen = QtGui.QGuiApplication.primaryScreen()
            if screen:
                geom = screen.geometry()
                x = geom.width() // 2 - self.width() // 2
                y = geom.height() - 100
                self.move(x, y)

            self.show()
            self.raise_()
            # Skip activateWindow on Wayland to avoid warnings
            if os.environ.get('WAYLAND_DISPLAY') is None:
                try:
                    self.activateWindow()
                except Exception:
                    pass
        except Exception:
            pass


class MessagingWindow(QtWidgets.QMainWindow):
    """Modern messaging app window with status tags under sent messages"""

    def __init__(self, block):
        super().__init__()
        self.block = block
        self.contacts = {}
        self.current_contact = None
        # chat_history[address] = list of {timestamp, is_sent, message, delivery}
        # delivery: None (pending), True (delivered), False (failed)
        self.chat_history = {}
        self.contacts_file = 'radio_contacts.json'
        self.history_file = 'radio_history.json'

        # Runtime map to track status QLabel for pending sent messages:
        # pending_map[address] = list of QLabel (order of sent messages)
        self.pending_map = {}

        self.load_contacts()
        self.load_chat_history()
        self.init_ui()
        # Render contacts after UI init
        for address in sorted(self.contacts.keys()):
            self.add_contact_item(self.contacts[address])

    # ================= UI INIT =================
    def init_ui(self):
        """Initialize modern messaging UI"""
        self.setWindowTitle("User2")
        self.setGeometry(100, 100, 1200, 750)
        self.setStyleSheet("""
            QMainWindow {
                background-color: #F5F6FA;
            }
        """)

        # Main container
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        main_layout = QtWidgets.QHBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Left sidebar (Contacts)
        self.setup_sidebar(main_layout)

        # Right side (Chat area)
        self.setup_chat_area(main_layout)

        # Status bar
        self.statusBar().showMessage("Ready")
        self.statusBar().setStyleSheet("background-color: white; color: #2C3E50;")

    def setup_sidebar(self, parent_layout):
        """Setup contacts sidebar"""
        sidebar = QtWidgets.QWidget()
        sidebar.setFixedWidth(300)
        sidebar.setStyleSheet("""
            QWidget {
                background-color: #2C3E50;
                color: white;
            }
        """)

        sidebar_layout = QtWidgets.QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(0)

        # Header
        header = QtWidgets.QWidget()
        header.setStyleSheet("background-color: #1A252F; padding: 20px;")
        header_layout = QtWidgets.QVBoxLayout(header)
        header_layout.setSpacing(12)

        title = QtWidgets.QLabel("Radio Messenger")
        title.setStyleSheet("font-size: 20px; font-weight: bold; color: white;")
        header_layout.addWidget(title)

        # Search bar
        self.search_input = QtWidgets.QLineEdit()
        self.search_input.setPlaceholderText("🔍 Search contacts...")
        self.search_input.setStyleSheet("""
            QLineEdit {
                background-color: #34495E;
                border: 1px solid #475569;
                border-radius: 6px;
                padding: 8px 12px;
                color: white;
                font-size: 12px;
            }
            QLineEdit:focus {
                border: 2px solid #3498DB;
                background-color: #3A4F63;
            }
            QLineEdit::placeholder {
                color: #95A5A6;
            }
        """)
        self.search_input.textChanged.connect(self.filter_contacts)
        header_layout.addWidget(self.search_input)

        # Add contact button
        add_btn = QtWidgets.QPushButton("➕ Add Contact")
        add_btn.setStyleSheet("""
            QPushButton {
                background-color: #3498DB;
                color: white;
                border: none;
                padding: 10px;
                border-radius: 6px;
                font-weight: bold;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #2980B9;
            }
            QPushButton:pressed {
                background-color: #21618C;
            }
        """)
        add_btn.setCursor(QtCore.Qt.PointingHandCursor)
        add_btn.clicked.connect(self.add_contact_dialog)
        header_layout.addWidget(add_btn)

        sidebar_layout.addWidget(header)

        # Contacts list
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("""
            QScrollArea {
                border: none;
                background-color: #2C3E50;
            }
            QScrollBar:vertical {
                background-color: #2C3E50;
                width: 10px;
            }
            QScrollBar::handle:vertical {
                background-color: #34495E;
                border-radius: 5px;
                min-height: 20px;
            }
            QScrollBar::handle:vertical:hover {
                background-color: #425A74;
            }
        """)

        self.contacts_widget = QtWidgets.QWidget()
        self.contacts_layout = QtWidgets.QVBoxLayout(self.contacts_widget)
        self.contacts_layout.setContentsMargins(8, 8, 8, 8)
        self.contacts_layout.setSpacing(6)
        self.contacts_layout.addStretch()

        scroll.setWidget(self.contacts_widget)
        sidebar_layout.addWidget(scroll)

        parent_layout.addWidget(sidebar)

    def setup_chat_area(self, parent_layout):
        """Setup main chat area"""
        chat_container = QtWidgets.QWidget()
        chat_container.setStyleSheet("background-color: #F5F6FA;")
        chat_layout = QtWidgets.QVBoxLayout(chat_container)
        chat_layout.setContentsMargins(0, 0, 0, 0)
        chat_layout.setSpacing(0)

        # Chat header
        self.chat_header = QtWidgets.QWidget()
        self.chat_header.setStyleSheet("""
            QWidget {
                background-color: white;
                border-bottom: 2px solid #E8EAED;
            }
        """)
        header_layout = QtWidgets.QHBoxLayout(self.chat_header)
        header_layout.setContentsMargins(20, 15, 20, 15)
        header_layout.setSpacing(15)

        # Avatar for selected contact
        self.header_avatar = QtWidgets.QLabel()
        self.header_avatar.setFixedSize(45, 45)
        self.header_avatar.setAlignment(QtCore.Qt.AlignCenter)
        self.header_avatar.setStyleSheet("""
            background-color: #E0E0E0;
            color: white;
            border-radius: 22px;
            font-size: 18px;
            font-weight: bold;
        """)
        self.header_avatar.hide()
        header_layout.addWidget(self.header_avatar)

        # Title and status
        title_layout = QtWidgets.QVBoxLayout()
        title_layout.setSpacing(2)

        self.chat_title = QtWidgets.QLabel("Select a contact to start messaging")
        self.chat_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #2C3E50;")
        title_layout.addWidget(self.chat_title)

        status_layout = QtWidgets.QHBoxLayout()
        self.status_indicator = QtWidgets.QLabel("●")
        self.status_indicator.setStyleSheet("color: #95A5A6; font-size: 12px;")
        status_layout.addWidget(self.status_indicator)

        self.status_text = QtWidgets.QLabel("Ready")
        self.status_text.setStyleSheet("color: #7F8C8D; font-size: 12px;")
        status_layout.addWidget(self.status_text)
        title_layout.addLayout(status_layout)

        header_layout.addLayout(title_layout)
        header_layout.addStretch()

        # Contact options button
        self.contact_menu_btn = QtWidgets.QPushButton("⋮")
        self.contact_menu_btn.setFixedSize(40, 40)
        self.contact_menu_btn.setStyleSheet("""
            QPushButton {
                background-color: transparent;
                border: none;
                font-size: 18px;
                color: #2C3E50;
            }
            QPushButton:hover {
                background-color: #F0F0F0;
                border-radius: 6px;
            }
        """)
        self.contact_menu_btn.setCursor(QtCore.Qt.PointingHandCursor)
        self.contact_menu_btn.clicked.connect(self.show_contact_menu)
        self.contact_menu_btn.hide()
        header_layout.addWidget(self.contact_menu_btn)

        chat_layout.addWidget(self.chat_header)

        # Messages area
        self.messages_scroll = QtWidgets.QScrollArea()
        self.messages_scroll.setWidgetResizable(True)
        self.messages_scroll.setStyleSheet("""
            QScrollArea {
                border: none;
                background-color: #F5F6FA;
            }
            QScrollBar:vertical {
                background-color: #F5F6FA;
                width: 10px;
            }
            QScrollBar::handle:vertical {
                background-color: #D0D0D0;
                border-radius: 5px;
                min-height: 20px;
            }
        """)

        self.messages_widget = QtWidgets.QWidget()
        self.messages_layout = QtWidgets.QVBoxLayout(self.messages_widget)
        self.messages_layout.setContentsMargins(20, 20, 20, 20)
        self.messages_layout.setSpacing(10)
        self.messages_layout.addStretch()

        self.messages_scroll.setWidget(self.messages_widget)
        chat_layout.addWidget(self.messages_scroll)

        # Input area
        input_container = QtWidgets.QWidget()
        input_container.setStyleSheet("""
            QWidget {
                background-color: white;
                border-top: 2px solid #E8EAED;
            }
        """)
        input_layout = QtWidgets.QHBoxLayout(input_container)
        input_layout.setContentsMargins(20, 15, 20, 15)
        input_layout.setSpacing(12)

        self.message_input = QtWidgets.QLineEdit()
        self.message_input.setPlaceholderText("Type a message...")
        self.message_input.setMinimumHeight(40)
        self.message_input.setStyleSheet("""
            QLineEdit {
                border: 2px solid #E8EAED;
                border-radius: 20px;
                padding: 10px 15px;
                font-size: 14px;
                background-color: #F8F9FA;
                color: #2C3E50;
            }
            QLineEdit:focus {
                border: 2px solid #3498DB;
                background-color: white;
            }
            QLineEdit::placeholder {
                color: #B0BEC5;
            }
        """)
        self.message_input.returnPressed.connect(self.send_message)
        self.message_input.setEnabled(False)
        input_layout.addWidget(self.message_input)

        self.send_btn = QtWidgets.QPushButton("Send")
        self.send_btn.setMinimumHeight(40)
        self.send_btn.setMinimumWidth(80)
        self.send_btn.setStyleSheet("""
            QPushButton {
                background-color: #3498DB;
                color: white;
                border: none;
                border-radius: 20px;
                padding: 10px 30px;
                font-weight: bold;
                font-size: 14px;
            }
            QPushButton:hover {
                background-color: #2980B9;
            }
            QPushButton:pressed {
                background-color: #21618C;
            }
            QPushButton:disabled {
                background-color: #BDC3C7;
            }
        """)
        self.send_btn.setCursor(QtCore.Qt.PointingHandCursor)
        self.send_btn.clicked.connect(self.send_message)
        self.send_btn.setEnabled(False)
        input_layout.addWidget(self.send_btn)

        chat_layout.addWidget(input_container)

        parent_layout.addWidget(chat_container)

    # ================= CONTACTS =================
    def add_contact_dialog(self):
        """Show enhanced dialog to add new contact"""
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Add New Contact")
        dialog.setModal(True)
        dialog.setFixedSize(450, 300)
        dialog.setStyleSheet("""
            QDialog {
                background-color: white;
            }
        """)

        layout = QtWidgets.QVBoxLayout(dialog)
        layout.setSpacing(15)
        layout.setContentsMargins(25, 25, 25, 25)

        # Title
        title = QtWidgets.QLabel("Add New Contact")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #2C3E50;")
        layout.addWidget(title)

        # Form layout
        form_layout = QtWidgets.QFormLayout()
        form_layout.setSpacing(12)
        form_layout.setLabelAlignment(QtCore.Qt.AlignLeft)

        # Name input
        name_label = QtWidgets.QLabel("Contact Name:")
        name_label.setStyleSheet("font-weight: bold; color: #34495E;")
        name_input = QtWidgets.QLineEdit()
        name_input.setPlaceholderText("e.g., Alice, Bob")
        name_input.setStyleSheet("""
            QLineEdit {
                border: 2px solid #E8EAED;
                border-radius: 6px;
                padding: 8px 12px;
                font-size: 13px;
                background-color: #F8F9FA;
            }
            QLineEdit:focus {
                border: 2px solid #3498DB;
                background-color: white;
            }
        """)
        name_input.setMinimumHeight(35)
        form_layout.addRow(name_label, name_input)

        # Address input with validation
        addr_label = QtWidgets.QLabel("Hex Address:")
        addr_label.setStyleSheet("font-weight: bold; color: #34495E;")
        addr_input = QtWidgets.QLineEdit()
        addr_input.setPlaceholderText("e.g., 0102, ABCD")
        addr_input.setMaxLength(4)
        addr_input.setStyleSheet("""
            QLineEdit {
                border: 2px solid #E8EAED;
                border-radius: 6px;
                padding: 8px 12px;
                font-size: 13px;
                background-color: #F8F9FA;
                font-family: monospace;
            }
            QLineEdit:focus {
                border: 2px solid #3498DB;
                background-color: white;
            }
        """)
        addr_input.setMinimumHeight(35)
        addr_input.textChanged.connect(lambda: self.validate_hex_input(addr_input))
        form_layout.addRow(addr_label, addr_input)

        # Validation message
        validation_label = QtWidgets.QLabel()
        validation_label.setStyleSheet("color: #E74C3C; font-size: 11px;")
        validation_label.hide()
        form_layout.addRow("", validation_label)

        layout.addLayout(form_layout)
        layout.addSpacing(10)

        # Error message display
        error_label = QtWidgets.QLabel()
        error_label.setStyleSheet("color: #E74C3C; font-size: 12px; padding: 8px; background-color: #FADBD8; border-radius: 4px;")
        error_label.setWordWrap(True)
        error_label.hide()
        layout.addWidget(error_label)

        # Buttons
        btn_layout = QtWidgets.QHBoxLayout()
        btn_layout.addStretch()

        cancel_btn = QtWidgets.QPushButton("Cancel")
        cancel_btn.setMinimumWidth(100)
        cancel_btn.setMinimumHeight(35)
        cancel_btn.setStyleSheet("""
            QPushButton {
                background-color: #ECF0F1;
                color: #2C3E50;
                border: none;
                border-radius: 6px;
                font-weight: bold;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #D5DBDB;
            }
        """)
        cancel_btn.setCursor(QtCore.Qt.PointingHandCursor)
        cancel_btn.clicked.connect(dialog.reject)
        btn_layout.addWidget(cancel_btn)

        add_btn = QtWidgets.QPushButton("Add Contact")
        add_btn.setMinimumWidth(120)
        add_btn.setMinimumHeight(35)
        add_btn.setStyleSheet("""
            QPushButton {
                background-color: #27AE60;
                color: white;
                border: none;
                border-radius: 6px;
                font-weight: bold;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #229954;
            }
            QPushButton:pressed {
                background-color: #1E8449;
            }
        """)
        add_btn.setCursor(QtCore.Qt.PointingHandCursor)
        add_btn.clicked.connect(lambda: self.add_contact(
            name_input.text().strip(),
            addr_input.text().strip(),
            dialog,
            error_label
        ))
        btn_layout.addWidget(add_btn)

        layout.addLayout(btn_layout)

        dialog.exec_()

    def validate_hex_input(self, input_widget):
        """Validate hexadecimal input in real-time"""
        text = input_widget.text().upper()
        input_widget.blockSignals(True)

        filtered = ''.join(c for c in text if c in '0123456789ABCDEF')
        input_widget.setText(filtered)

        input_widget.blockSignals(False)

    def add_contact(self, name, address, dialog, error_label):
        """Add a new contact with validation"""
        if not name:
            error_label.setText("⚠ Please enter a contact name")
            error_label.show()
            return

        if len(name) > 50:
            error_label.setText("⚠ Contact name must be less than 50 characters")
            error_label.show()
            return

        if not address:
            error_label.setText("⚠ Please enter a hex address")
            error_label.show()
            return

        if len(address) != 4:
            error_label.setText("⚠ Address must be exactly 4 hexadecimal characters")
            error_label.show()
            return

        try:
            int(address, 16)
        except ValueError:
            error_label.setText("⚠ Address must contain only hexadecimal characters (0-9, A-F)")
            error_label.show()
            return

        address = address.upper()

        if address in self.contacts:
            error_label.setText(f"⚠ A contact with address {address} already exists")
            error_label.show()
            return

        colors = ["#E74C3C", "#9B59B6", "#3498DB", "#1ABC9C", "#F39C12", "#E67E22", "#1A92A1", "#D71C6D"]
        color = colors[len(self.contacts) % len(colors)]
        contact = Contact(name, address, color)

        self.contacts[address] = contact
        if address not in self.chat_history:
            self.chat_history[address] = []
        if address not in self.pending_map:
            self.pending_map[address] = []

        self.save_contacts()
        self.save_chat_history()

        self.add_contact_item(contact)
        self.show_toast(f"✓ Contact '{name}' added successfully")
        dialog.accept()

    def add_contact_item(self, contact):
        """Add contact item to sidebar with enhanced UI"""
        item = QtWidgets.QPushButton()
        item.setFixedHeight(80)
        item.setCursor(QtCore.Qt.PointingHandCursor)

        item_layout = QtWidgets.QHBoxLayout(item)
        item_layout.setContentsMargins(12, 8, 12, 8)
        item_layout.setSpacing(12)

        avatar = QtWidgets.QLabel(contact.name[0].upper())
        avatar.setFixedSize(50, 50)
        avatar.setAlignment(QtCore.Qt.AlignCenter)
        avatar.setStyleSheet(f"""
            background-color: {contact.color};
            color: white;
            border-radius: 25px;
            font-size: 20px;
            font-weight: bold;
        """)
        item_layout.addWidget(avatar)

        info_layout = QtWidgets.QVBoxLayout()
        info_layout.setSpacing(3)

        name_label = QtWidgets.QLabel(contact.name)
        name_label.setStyleSheet("color: white; font-weight: bold; font-size: 14px;")
        info_layout.addWidget(name_label)

        addr_label = QtWidgets.QLabel(f"0x{contact.address}")
        addr_label.setStyleSheet("color: #95A5A6; font-size: 12px; font-family: monospace;")
        info_layout.addWidget(addr_label)

        item_layout.addLayout(info_layout)
        item_layout.addStretch()

        badge = QtWidgets.QLabel()
        badge.setFixedSize(28, 28)
        badge.setAlignment(QtCore.Qt.AlignCenter)
        badge.setStyleSheet("""
            background-color: #E74C3C;
            color: white;
            border-radius: 14px;
            font-size: 11px;
            font-weight: bold;
        """)
        badge.hide()
        item_layout.addWidget(badge)

        contact.badge_widget = badge
        contact.button_widget = item
        contact.avatar_widget = avatar

        item.setStyleSheet("""
            QPushButton {
                background-color: transparent;
                border: none;
                text-align: left;
                border-radius: 6px;
            }
            QPushButton:hover {
                background-color: #34495E;
            }
            QPushButton:pressed {
                background-color: #2C3E50;
            }
        """)

        item.clicked.connect(lambda: self.select_contact(contact))
        self.contacts_layout.insertWidget(self.contacts_layout.count() - 1, item)

    def show_contact_menu(self):
        """Show context menu for contact"""
        if not self.current_contact:
            return

        menu = QtWidgets.QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: white;
                color: #2C3E50;
                border: 1px solid #E8EAED;
                border-radius: 4px;
                padding: 4px 0px;
            }
            QMenu::item {
                padding: 8px 16px;
            }
            QMenu::item:selected {
                background-color: #E8EAED;
            }
        """)

        edit_action = menu.addAction("✏  Edit Contact")
        edit_action.triggered.connect(self.edit_contact_dialog)

        delete_action = menu.addAction("🗑  Delete Contact")
        delete_action.triggered.connect(self.delete_contact_confirm)

        menu.exec_(QtGui.QCursor.pos())

    def edit_contact_dialog(self):
        """Show dialog to edit contact"""
        if not self.current_contact:
            return

        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Edit Contact")
        dialog.setModal(True)
        dialog.setFixedSize(450, 250)

        layout = QtWidgets.QVBoxLayout(dialog)
        layout.setSpacing(15)
        layout.setContentsMargins(25, 25, 25, 25)

        title = QtWidgets.QLabel("Edit Contact")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #2C3E50;")
        layout.addWidget(title)

        form_layout = QtWidgets.QFormLayout()
        form_layout.setSpacing(12)

        name_label = QtWidgets.QLabel("Contact Name:")
        name_input = QtWidgets.QLineEdit()
        name_input.setText(self.current_contact.name)
        name_input.setMinimumHeight(35)
        name_input.setStyleSheet("""
            QLineEdit {
                border: 2px solid #E8EAED;
                border-radius: 6px;
                padding: 8px 12px;
                font-size: 13px;
                background-color: #F8F9FA;
            }
            QLineEdit:focus {
                border: 2px solid #3498DB;
                background-color: white;
            }
        """)
        form_layout.addRow(name_label, name_input)

        addr_label = QtWidgets.QLabel("Address:")
        addr_display = QtWidgets.QLineEdit()
        addr_display.setText(f"0x{self.current_contact.address}")
        addr_display.setReadOnly(True)
        addr_display.setMinimumHeight(35)
        addr_display.setStyleSheet("""
            QLineEdit {
                border: 2px solid #E8EAED;
                border-radius: 6px;
                padding: 8px 12px;
                font-size: 13px;
                background-color: #F0F0F0;
                color: #7F8C8D;
                font-family: monospace;
            }
        """)
        form_layout.addRow(addr_label, addr_display)

        layout.addLayout(form_layout)
        layout.addStretch()

        btn_layout = QtWidgets.QHBoxLayout()
        btn_layout.addStretch()

        cancel_btn = QtWidgets.QPushButton("Cancel")
        cancel_btn.setMinimumWidth(100)
        cancel_btn.setMinimumHeight(35)
        cancel_btn.setStyleSheet("""
            QPushButton {
                background-color: #ECF0F1;
                color: #2C3E50;
                border: none;
                border-radius: 6px;
                font-weight: bold;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #D5DBDB;
            }
        """)
        cancel_btn.clicked.connect(dialog.reject)
        btn_layout.addWidget(cancel_btn)

        save_btn = QtWidgets.QPushButton("Save Changes")
        save_btn.setMinimumWidth(120)
        save_btn.setMinimumHeight(35)
        save_btn.setStyleSheet("""
            QPushButton {
                background-color: #3498DB;
                color: white;
                border: none;
                border-radius: 6px;
                font-weight: bold;
                font-size: 13px;
            }
            QPushButton:hover {
                background-color: #2980B9;
            }
        """)
        save_btn.clicked.connect(lambda: self.save_contact_changes(name_input.text().strip(), dialog))
        btn_layout.addWidget(save_btn)

        layout.addLayout(btn_layout)
        dialog.exec_()

    def save_contact_changes(self, new_name, dialog):
        """Save contact changes"""
        if not new_name:
            QtWidgets.QMessageBox.warning(dialog, "Invalid", "Contact name cannot be empty")
            return

        if len(new_name) > 50:
            QtWidgets.QMessageBox.warning(dialog, "Invalid", "Contact name is too long")
            return

        self.current_contact.name = new_name
        self.save_contacts()

        # Update UI label in button
        # Find name label inside the button widget
        btn_layout = self.current_contact.button_widget.layout()
        for i in range(btn_layout.count()):
            widget = btn_layout.itemAt(i).widget()
            if isinstance(widget, QtWidgets.QWidget) and widget.layout():
                inner_layout = widget.layout()
                for j in range(inner_layout.count()):
                    w = inner_layout.itemAt(j).widget()
                    if isinstance(w, QtWidgets.QLabel) and w.text() != f"0x{self.current_contact.address}":
                        w.setText(new_name)
                        break

        self.chat_title.setText(f"{new_name} (0x{self.current_contact.address})")
        self.show_toast(f"✓ Contact updated to '{new_name}'")
        dialog.accept()

    def delete_contact_confirm(self):
        """Confirm and delete contact"""
        if not self.current_contact:
            return

        reply = QtWidgets.QMessageBox.question(
            self,
            "Delete Contact",
            f"Are you sure you want to delete '{self.current_contact.name}'?\nThis will also delete all chat history.",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No
        )

        if reply == QtWidgets.QMessageBox.Yes:
            self.delete_contact()

    def delete_contact(self):
        """Delete current contact"""
        address = self.current_contact.address

        if self.current_contact.button_widget:
            self.current_contact.button_widget.deleteLater()

        if address in self.contacts:
            del self.contacts[address]
        if address in self.chat_history:
            del self.chat_history[address]
        if address in self.pending_map:
            del self.pending_map[address]

        self.save_contacts()
        self.save_chat_history()

        self.current_contact = None
        self.chat_title.setText("Select a contact to start messaging")
        self.message_input.setEnabled(False)
        self.send_btn.setEnabled(False)
        self.contact_menu_btn.hide()
        self.header_avatar.hide()

        while self.messages_layout.count() > 1:
            item = self.messages_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        self.show_toast("✓ Contact deleted")

    def filter_contacts(self, text):
        """Filter contacts by search text"""
        search_text = text.lower()

        for address, contact in self.contacts.items():
            if contact.button_widget:
                match = (search_text in contact.name.lower() or
                         search_text in address.lower())
                contact.button_widget.setVisible(match)

    def select_contact(self, contact):
        """Select a contact and show chat"""
        if self.current_contact and self.current_contact.button_widget:
            self.current_contact.button_widget.setStyleSheet("""
                QPushButton {
                    background-color: transparent;
                    border: none;
                    text-align: left;
                    border-radius: 6px;
                }
                QPushButton:hover {
                    background-color: #34495E;
                }
            """)

        self.current_contact = contact
        contact.button_widget.setStyleSheet("""
            QPushButton {
                background-color: #34495E;
                border: none;
                text-align: left;
                border-radius: 6px;
                border-left: 4px solid #3498DB;
            }
        """)

        contact.unread_count = 0
        contact.badge_widget.hide()

        self.chat_title.setText(f"{contact.name} (0x{contact.address})")
        self.header_avatar.setText(contact.name[0].upper())
        self.header_avatar.setStyleSheet(f"""
            background-color: {contact.color};
            color: white;
            border-radius: 22px;
            font-size: 18px;
            font-weight: bold;
        """)
        self.header_avatar.show()
        self.contact_menu_btn.show()

        self.message_input.setEnabled(True)
        self.send_btn.setEnabled(True)
        self.message_input.setFocus()

        self.load_chat_history_view(contact.address)

    # ================= CHAT VIEW & MESSAGE BUBBLES =================
    def load_chat_history_view(self, address):
        """Load and display chat history for selected contact"""
        while self.messages_layout.count() > 1:
            item = self.messages_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if address not in self.pending_map:
            self.pending_map[address] = []

        # Render messages
        if address in self.chat_history:
            for entry in self.chat_history[address]:
                ts = entry.get('timestamp')
                sent = entry.get('is_sent', False)
                msg = entry.get('message', '')
                delivery = entry.get('delivery', None)
                self.add_message_bubble(address, msg, sent, ts, False, delivery)

        QtCore.QTimer.singleShot(100, self.scroll_to_bottom)

    def add_message_bubble(self, address, message, is_sent, timestamp=None, animate=True, delivery=None):
        """Add a message bubble to the chat with status tag for sent messages"""
        if timestamp is None:
            timestamp = datetime.now().strftime("%H:%M")

        container = QtWidgets.QWidget()
        container_layout = QtWidgets.QHBoxLayout(container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        if is_sent:
            container_layout.addStretch()

        bubble = QtWidgets.QWidget()
        bubble_layout = QtWidgets.QVBoxLayout(bubble)
        bubble_layout.setContentsMargins(14, 10, 14, 6)
        bubble_layout.setSpacing(4)

        msg_label = QtWidgets.QLabel(message)
        msg_label.setWordWrap(True)
        msg_label.setMaximumWidth(450)
        msg_label.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        bubble_layout.addWidget(msg_label)

        time_label = QtWidgets.QLabel(timestamp)
        time_label.setAlignment(QtCore.Qt.AlignRight if is_sent else QtCore.Qt.AlignLeft)
        time_label.setObjectName("time")
        bubble_layout.addWidget(time_label)

        status_label = None
        if is_sent:
            status_label = QtWidgets.QLabel()
            bubble_layout.addWidget(status_label)
            # Initial status text/color
            if delivery is True:
                status_label.setText("✓ Delivered")
                status_label.setStyleSheet("color: #27AE60; font-size: 11px;")
            elif delivery is False:
                status_label.setText("✗ Failed")
                status_label.setStyleSheet("color: #E74C3C; font-size: 11px;")
            else:
                status_label.setText("… Sending")
                status_label.setStyleSheet("color: #95A5A6; font-size: 11px;")
                # Track pending for later update
                self.pending_map.setdefault(address, []).append(status_label)

        if is_sent:
            bubble.setStyleSheet("""
                QWidget {
                    background-color: #3498DB;
                    border-radius: 15px;
                }
                QLabel {
                    color: white;
                    font-size: 14px;
                }
                QLabel#time {
                    font-size: 11px;
                    color: rgba(255, 255, 255, 0.85);
                }
            """)
        else:
            bubble.setStyleSheet("""
                QWidget {
                    background-color: white;
                    border-radius: 15px;
                }
                QLabel {
                    color: #2C3E50;
                    font-size: 14px;
                }
                QLabel#time {
                    font-size: 11px;
                    color: #95A5A6;
                }
            """)

        container_layout.addWidget(bubble)
        if not is_sent:
            container_layout.addStretch()

        self.messages_layout.insertWidget(self.messages_layout.count() - 1, container)

        # Ensure history has delivery field persisted
        if address not in self.chat_history:
            self.chat_history[address] = []
        if delivery is None and not any(
            (entry.get('timestamp') == timestamp and entry.get('message') == message and entry.get('is_sent') == is_sent)
            for entry in self.chat_history[address]
        ):
            self.chat_history[address].append({
                'timestamp': timestamp,
                'is_sent': is_sent,
                'message': message,
                'delivery': (None if is_sent else True)
            })
            self.save_chat_history()

        if animate:
            QtCore.QTimer.singleShot(50, self.scroll_to_bottom)

    def scroll_to_bottom(self):
        """Scroll messages to bottom"""
        scrollbar = self.messages_scroll.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def send_message(self):
        """Send a message"""
        if not self.current_contact:
            return

        message = self.message_input.text().strip()
        if not message:
            return

        addr = self.current_contact.address
        if self.block.send_message(addr, message):
            timestamp = datetime.now().strftime("%H:%M")
            # Persist history with delivery=None
            self.chat_history.setdefault(addr, []).append({
                'timestamp': timestamp,
                'is_sent': True,
                'message': message,
                'delivery': None
            })
            self.save_chat_history()
            # Add bubble with Sending tag
            self.add_message_bubble(addr, message, True, timestamp, True, delivery=None)
            self.message_input.clear()
        else:
            QtWidgets.QMessageBox.critical(self, "Send Error",
                "Failed to send message. Check console for details.")

    @QtCore.pyqtSlot(str, str)
    def receive_message(self, address, message):
        """Handle received message"""
        timestamp = datetime.now().strftime("%H:%M")

        if address not in self.contacts:
            contact = Contact(f"Unknown-{address[:2]}", address, "#95A5A6")
            self.contacts[address] = contact
            self.chat_history[address] = []
            self.pending_map[address] = []
            self.add_contact_item(contact)
            self.save_contacts()

        self.chat_history[address].append({
            'timestamp': timestamp,
            'is_sent': False,
            'message': message,
            'delivery': True  # Received messages are shown as delivered (no tag)
        })
        self.save_chat_history()

        if self.current_contact and self.current_contact.address == address:
            self.add_message_bubble(address, message, False, timestamp, True, delivery=True)
        else:
            contact = self.contacts[address]
            contact.unread_count += 1
            contact.badge_widget.setText(str(contact.unread_count))
            contact.badge_widget.show()
            self.show_toast(f"Message from {contact.name}")

    @QtCore.pyqtSlot(bool)
    def update_status(self, success):
        """Update transmission status: last pending sent message for current contact"""
        # Update header indicator
        if success:
            self.status_indicator.setStyleSheet("color: #27AE60; font-size: 14px;")
            self.status_text.setText("✓ Delivered")
            self.status_text.setStyleSheet("color: #27AE60; font-size: 12px;")
        else:
            self.status_indicator.setStyleSheet("color: #E74C3C; font-size: 14px;")
            self.status_text.setText("✗ Failed")
            self.status_text.setStyleSheet("color: #E74C3C; font-size: 12px;")

        # Update the most recent pending sent bubble's tag
        addr = self.current_contact.address if self.current_contact else None
        if addr:
            pending_list = self.pending_map.get(addr, [])
            # Find the last pending tag (LIFO)
            while pending_list:
                status_label = pending_list.pop()
                if status_label is not None:
                    if success:
                        status_label.setText("✓ Delivered")
                        status_label.setStyleSheet("color: #27AE60; font-size: 11px;")
                    else:
                        status_label.setText("✗ Failed")
                        status_label.setStyleSheet("color: #E74C3C; font-size: 11px;")
                    break

            # Also update the persisted history: last is_sent with delivery=None
            hist = self.chat_history.get(addr, [])
            for i in range(len(hist) - 1, -1, -1):
                if hist[i].get('is_sent') and hist[i].get('delivery') is None:
                    hist[i]['delivery'] = True if success else False
                    break
            self.save_chat_history()

        QtCore.QTimer.singleShot(3000, self.reset_status)

    def reset_status(self):
        """Reset status indicator"""
        self.status_indicator.setStyleSheet("color: #95A5A6; font-size: 14px;")
        self.status_text.setText("Ready")
        self.status_text.setStyleSheet("color: #7F8C8D; font-size: 12px;")

    def show_toast(self, message, duration=3000):
        """Show toast notification safely"""
        try:
            def create_and_show():
                toast = ToastNotification(message, self, duration)
                toast.showNotification()
            QtCore.QTimer.singleShot(0, create_and_show)
        except Exception as e:
            print(f"[Toast Error] {e}")
            self.statusBar().showMessage(message, duration)

    # ================= PERSISTENCE =================
    def load_contacts(self):
        """Load contacts from file"""
        try:
            if os.path.exists(self.contacts_file):
                with open(self.contacts_file, 'r') as f:
                    data = json.load(f)
                    # data: {addr: {name, color}}
                    for addr, info in data.items():
                        self.contacts[addr] = Contact(info['name'], addr, info.get('color', '#4A90E2'))
                        if addr not in self.chat_history:
                            self.chat_history[addr] = []
                        if addr not in self.pending_map:
                            self.pending_map[addr] = []
        except Exception as e:
            print(f"[Error loading contacts] {e}")

    def save_contacts(self):
        """Save contacts to file"""
        try:
            data = {}
            for addr, contact in self.contacts.items():
                data[addr] = {
                    'name': contact.name,
                    'color': contact.color
                }
            with open(self.contacts_file, 'w') as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"[Error saving contacts] {e}")

    def load_chat_history(self):
        """Load chat history from file"""
        try:
            if os.path.exists(self.history_file):
                with open(self.history_file, 'r') as f:
                    loaded = json.load(f)
                    # Normalize entries to ensure 'delivery' field exists
                    self.chat_history = {}
                    for addr, msgs in loaded.items():
                        normalized = []
                        for m in msgs:
                            normalized.append({
                                'timestamp': m.get('timestamp'),
                                'is_sent': m.get('is_sent', False),
                                'message': m.get('message', ''),
                                'delivery': m.get('delivery', (None if m.get('is_sent', False) else True))
                            })
                        self.chat_history[addr] = normalized
            else:
                self.chat_history = {}
        except Exception as e:
            print(f"[Error loading history] {e}")
            self.chat_history = {}
        finally:
            # Initialize pending map for addresses present
            for addr in list(self.chat_history.keys()):
                if addr not in self.pending_map:
                    self.pending_map[addr] = []

    def save_chat_history(self):
        """Save chat history to file"""
        try:
            with open(self.history_file, 'w') as f:
                json.dump(self.chat_history, f, indent=2)
        except Exception as e:
            print(f"[Error saving history] {e}")

    def closeEvent(self, event):
        """Handle window close"""
        reply = QtWidgets.QMessageBox.question(
            self,
            "Exit Radio Messenger",
            "Are you sure you want to exit?",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No
        )

        if reply == QtWidgets.QMessageBox.Yes:
            self.save_contacts()
            self.save_chat_history()
            event.accept()
        else:
            event.ignore()
