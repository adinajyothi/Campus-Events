# CampusEvents – Campus Event Management System

**CampusEvents** is a modern, full-stack web application built with **Python Flask**, **SQLite**, **Bootstrap 5**, **qrcode**, **Pillow**, **Pandas**, and **Matplotlib**. It connects **Administrators**, **Event Managers**, and **Students** on one unified platform with dedicated role logins, QR-code ticketing, gate attendance verification, and downloadable analytics reports.

---

## Key Features

- **Dedicated Login Portals (Admin, Event Manager, Student)**:
  - **Admin Login (`/login/admin`)**: Approve/reject submitted events, add/edit/delete event managers, manage all users, monitor registrations, view analytics, and export CSV reports.
  - **Event Manager Login (`/login/manager`)**: Create/edit/delete events with capacity limits and custom or themed banners, view registered students, verify student QR tickets (camera scan, QR image upload, or manual Ticket ID), prevent duplicate check-ins, and view event-wise reports.
  - **Student Login (`/login/student`) & Signup (`/signup`)**: Self-signup & login, search and filter upcoming events (`Technical`, `Cultural`, `Sports`), register with automatic duplicate & capacity validation, view and download branded PNG QR-code tickets.
- **QR Code Ticketing & Attendance Verification**:
  - Generates unique Ticket IDs (`CE-2026-E..S..-....`) and QR PNGs using `qrcode` + `Pillow`.
  - Branded downloadable pass cards rendered with `Pillow`.
  - Live webcam / QR image / manual Ticket ID verification with duplicate-entry and event-ownership protection.
- **Event Calendar & Lifecycle Automation (Asia/Kolkata IST)**:
  - Interactive `/calendar` page supporting Monthly, Weekly, and Daily views with category filtering and visual indicators for **Upcoming**, **Ongoing**, and **Completed** events.
  - Events track `start_date`, `end_date`, `start_time`, and `end_time`, automatically transitioning to `COMPLETED` once end time passes and closing registration for completed events.
- **Reports & Analytics**:
  - Clean, clearly organized Reports page (`/reports`) with Matplotlib charts (Event-wise Registrations vs Attendance, Category-wise Breakdown, Approved Events by Status) and Pandas-powered CSV downloads.

---

## Project Folder Structure

Save all files inside your project folder (`c:\Users\adina\OneDrive\Desktop\python project\`):

```text
python project/
├── app.py                        # Main Flask application, routes, auth & QR verification logic
├── database.py                   # SQLite schema initialization & sample data seeder
├── utils.py                      # QR generation, Pillow pass cards, Pandas/Matplotlib analytics & CSV
├── requirements.txt              # Python package dependencies
├── README.md                     # Setup, VS Code run guide & documentation
├── campus_events.db              # SQLite database (auto-created & seeded on first run)
├── static/
│   ├── css/
│   │   └── style.css             # Warm neutral theme (ivory, beige, soft grey & charcoal)
│   ├── js/
│   │   └── main.js               # Navbar scroll, demo login autofill & alert helpers
│   ├── images/                   # Hero, About, and event category artwork PNGs
│   ├── qrcodes/                  # Generated QR code PNG files per ticket
│   ├── uploads/                  # Uploaded custom event banner images
│   └── charts/                   # Generated Matplotlib analytics charts
├── templates/
│   ├── base.html                 # Shared layout, navbar, role login menu & footer
│   ├── index.html                # 1. Home Page
│   ├── about.html                # 2. About Us Page
│   ├── events.html               # 3. Events Page
│   ├── calendar.html             # 4. Event Calendar (Month / Week / Day)
│   ├── event_details.html        # 5. Event Details Page
│   ├── login.html                # 5. Role Login Page (Admin, Event Manager & Student)
│   ├── signup.html               # 6. Student Signup Page
│   ├── admin_dashboard.html      # 7. Admin Dashboard
│   ├── manager_dashboard.html    # 8. Event Manager Dashboard
│   ├── student_dashboard.html    # 9. Student Dashboard
│   ├── create_event.html         # 10. Create / Edit Event Page
│   ├── event_register.html       # 11. Event Registration Page
│   ├── qr_ticket.html            # 12. QR Ticket Page
│   ├── attendance_verify.html    # 13. Attendance Verification Page
│   ├── reports.html              # 14. Reports & Analytics Page
│   ├── contact.html              # 15. Contact Page
│   └── error.html                # 400 / 404 Error Page
└── tests/
    └── test_campus_events.py     # Automated pytest integration test suite
```

---

## Installation & Setup Commands

1. **Open a terminal in the project folder**:
   ```powershell
   cd "c:\Users\adina\OneDrive\Desktop\python project"
   ```

2. **(Recommended) Create & activate a virtual environment**:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
   *(If `python` is not on your PATH, use `C:\Users\adina\AppData\Local\Programs\Python\Python313\python.exe`.)*

3. **Install required dependencies**:
   ```powershell
   pip install -r requirements.txt
   ```

4. **Run the Flask application**:
   ```powershell
   python app.py
   ```
   Open your browser to: **http://127.0.0.1:5000**

---

## How to Activate `.venv` and Run in VS Code

1. Open **VS Code**, then click **File → Open Folder...** and select `c:\Users\adina\OneDrive\Desktop\python project`.
2. `.vscode/settings.json` is pre-configured to automatically select `.venv\Scripts\python.exe` and activate `.venv` in new terminals. To verify or select manually:
   - Press `Ctrl + Shift + P` → type **Python: Select Interpreter** → choose **`.\.venv\Scripts\python.exe`**.
3. Open a new integrated terminal in VS Code (`Ctrl + Shift + \`` or **Terminal → New Terminal**). You should see **`(.venv)`** at the start of the prompt.
   - If `(.venv)` does not appear in PowerShell, activate it manually:
     ```powershell
     .\.venv\Scripts\Activate.ps1
     ```
   - If Windows PowerShell shows a script-execution error (`running scripts is disabled on this system`), run this once for your user and then activate again:
     ```powershell
     Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
     .\.venv\Scripts\Activate.ps1
     ```
   - Alternatively, you can activate in Command Prompt (`cmd`) without changing PowerShell policy:
     ```cmd
     .venv\Scripts\activate.bat
     ```
4. With `(.venv)` active, run the Flask server:
   ```powershell
   python app.py
   ```
   (Or press `F5` in VS Code to launch via `.vscode/launch.json`.)
5. Click `http://127.0.0.1:5000` in the terminal (Hold `Ctrl` + Click) to launch CampusEvents in your browser.

---

## Sample Demo Login Accounts

The database auto-seeds on first launch (`campus_events.db`). You can also use the **Demo Credentials** autofill buttons directly on `/login`, `/login/admin`, `/login/manager`, or `/login/student`:

| Role | Login URL | Email | Password |
| :--- | :--- | :--- | :--- |
| **Admin** | `/login/admin` | `admin@campus.edu` | `Admin@123` |
| **Event Manager (Tech)** | `/login/manager` | `priya.sharma@campus.edu` | `Manager@123` |
| **Event Manager (Cultural)** | `/login/manager` | `rohan.verma@campus.edu` | `Manager@123` |
| **Event Manager (Sports)** | `/login/manager` | `ananya.iyer@campus.edu` | `Manager@123` |
| **Student** | `/login/student` | `aarav@student.edu` | `Student@123` |
| **Student** | `/login/student` | `diya@student.edu` | `Student@123` |

---

## Running Automated Tests

Verify all routes, role login portals, role permissions, registration capacity checks, QR ticket generation, duplicate attendance prevention, and CSV reports:

```powershell
python -m pytest -v
```
