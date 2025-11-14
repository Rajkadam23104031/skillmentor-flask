import os
import re
import sqlite3
import tempfile
import subprocess
import json
import random
from datetime import datetime
from functools import wraps


from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, jsonify, session, g, send_file
)

from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

# Optional (safe if missing)
try:
    from flask_talisman import Talisman
except Exception:
    Talisman = None

# Optional Gemini (used for Round 1 scoring feedback)
try:
    import google.generativeai as genai
except Exception:
    genai = None

# Email for OTP
import smtplib
from email.mime.text import MIMEText

# Resume parse
import PyPDF2
import docx

# Certificate gen
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas as pdf_canvas
from reportlab.lib.units import inch
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, Frame
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.pdfmetrics import stringWidth

# OAuth
from authlib.integrations.flask_client import OAuth

from dotenv import load_dotenv


# -----------------------------------------------------------------------------
# App & Config
# -----------------------------------------------------------------------------
app = Flask(__name__)
app.jinja_env.globals.update(random=random.random)
load_dotenv()

app.secret_key = os.getenv('FLASK_SECRET_KEY', 'DEFAULT_SECRET_KEY_CHANGE_THIS')
app.config['DATABASE'] = 'interview.db'
app.config['PREFERRED_URL_SCHEME'] = 'https'
app.config['SESSION_COOKIE_SECURE'] = True
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['REMEMBER_COOKIE_SECURE'] = True

# Uploads
app.config['UPLOAD_FOLDER'] = os.path.join('static', 'uploads', 'resumes')
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
ALLOWED_EXTENSIONS = {'pdf', 'doc', 'docx'}

# Security headers (optional)
if Talisman:
    Talisman(app, content_security_policy=None)

# Google OAuth
oauth = OAuth(app)
GOOGLE_CLIENT_ID = os.getenv('GOOGLE_CLIENT_ID')
GOOGLE_CLIENT_SECRET = os.getenv('GOOGLE_CLIENT_SECRET')
oauth.register(
    name='google',
    client_id=GOOGLE_CLIENT_ID,
    client_secret=GOOGLE_CLIENT_SECRET,
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={'scope': 'openid email profile'}
)
GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID")
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET")

oauth.register(
    name="github",
    client_id=GITHUB_CLIENT_ID,
    client_secret=GITHUB_CLIENT_SECRET,
    access_token_url="https://github.com/login/oauth/access_token",
    authorize_url="https://github.com/login/oauth/authorize",
    api_base_url="https://api.github.com/",
    client_kwargs={"scope": "user:email"}
)
# Gemini
GEMINI_API_KEY = os.getenv('API_KEY')
GENAI_ENABLED = bool(GEMINI_API_KEY and genai is not None)
if GENAI_ENABLED:
    genai.configure(api_key=GEMINI_API_KEY)
else:
    print("WARNING: Gemini not configured. Round 1 will use fallback scoring.")


# -----------------------------------------------------------------------------
# DB Helpers
# -----------------------------------------------------------------------------
def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(app.config['DATABASE'])
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys = ON')
    return g.db

@app.teardown_appcontext
def close_db(error):
    if hasattr(g, 'db'):
        g.db.close()

def init_db():
    with app.app_context():
        db = get_db()
        # users
        db.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                name TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                full_name TEXT,
                bio TEXT,
                profile_photo_path TEXT
            )
        ''')
        # interviews: only round1 (personal) and round2 (hard)
        db.execute('''
            CREATE TABLE IF NOT EXISTS interviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                interview_type TEXT NOT NULL, -- 'round1' or 'round2'
                difficulty TEXT NOT NULL,     -- 'personal' or 'hard'
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (id)
            )
        ''')
        # responses: round1 Q/A + score; round2 result summary
        db.execute('''
            CREATE TABLE IF NOT EXISTS responses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                interview_id INTEGER NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                feedback TEXT,
                score REAL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (id),
                FOREIGN KEY (interview_id) REFERENCES interviews (id)
            )
        ''')
        # coding problems
        db.execute('''
            CREATE TABLE IF NOT EXISTS problems (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                slug TEXT UNIQUE NOT NULL,
                difficulty TEXT NOT NULL, -- 'hard'
                statement TEXT NOT NULL,
                input_format TEXT NOT NULL,
                output_format TEXT NOT NULL,
                starter_code TEXT NOT NULL
            )
        ''')
        # test cases
        db.execute('''
            CREATE TABLE IF NOT EXISTS test_cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                problem_id INTEGER NOT NULL,
                input_text TEXT NOT NULL,
                expected_output TEXT NOT NULL,
                is_hidden INTEGER DEFAULT 1,
                FOREIGN KEY (problem_id) REFERENCES problems (id) ON DELETE CASCADE
            )
        ''')
        # submissions
        db.execute('''
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                problem_id INTEGER NOT NULL,
                code TEXT NOT NULL,
                passed INTEGER NOT NULL,
                total INTEGER NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (id),
                FOREIGN KEY (problem_id) REFERENCES problems (id)
            )
        ''')

        db.commit()



def seed_problems(db):
    # Problem 1
    p1 = db.execute('SELECT id FROM problems WHERE slug=?', ('median-of-two-sorted-arrays',)).fetchone()
    if not p1:
        starter1 = (
            "# Read two arrays from stdin and print the median.\n"
            "# Input:\n"
            "# n m\n"
            "# a1 a2 ... an\n"
            "# b1 b2 ... bm\n"
            "# Output: a float or int median (no extra text)\n"
            "def read_ints():\n"
            "    import sys\n"
            "    return list(map(int, sys.stdin.readline().strip().split()))\n\n"
            "def median_of_two_sorted_arrays(A, B):\n"
            "    C = sorted(A + B)\n"
            "    n = len(C)\n"
            "    if n % 2 == 1:\n"
            "        return C[n//2]\n"
            "    else:\n"
            "        return (C[n//2 - 1] + C[n//2]) / 2\n\n"
            "def main():\n"
            "    n, m = read_ints()\n"
            "    A = read_ints()\n"
            "    B = read_ints()\n"
            "    ans = median_of_two_sorted_arrays(A, B)\n"
            "    if isinstance(ans, float) and ans.is_integer():\n"
            "        ans = int(ans)\n"
            "    print(ans)\n"
            "if __name__ == '__main__':\n"
            "    main()\n"
        )
        db.execute('''
            INSERT INTO problems (title, slug, difficulty, statement, input_format, output_format, starter_code)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            'Median of Two Sorted Arrays',
            'median-of-two-sorted-arrays',
            'hard',
            "Given two sorted arrays A and B (ascending), compute the median of the combined multiset.",
            "n m\\nA (n ints)\\nB (m ints)",
            "Single number: median",
            starter1
        ))
        pid = db.execute('SELECT id FROM problems WHERE slug=?', ('median-of-two-sorted-arrays',)).fetchone()['id']
        cases = [
            ("3 3\n1 3 8\n2 7 10\n", "5"),
            ("1 1\n1\n2\n", "1.5"),
            ("2 3\n1 2\n3 4 5\n", "3"),
            ("1 2\n100\n-1 1000\n", "100"),
        ]
        for i, (inp, out) in enumerate(cases):
            db.execute('INSERT INTO test_cases (problem_id, input_text, expected_output, is_hidden) VALUES (?,?,?,?)',
                       (pid, inp, out, 0 if i == 0 else 1))

    # Problem 2
    p2 = db.execute('SELECT id FROM problems WHERE slug=?', ('kth-element-two-arrays',)).fetchone()
    if not p2:
        starter2 = (
            "# Read arrays and k; print k-th smallest (1-indexed).\n"
            "def read_ints():\n"
            "    import sys\n"
            "    return list(map(int, sys.stdin.readline().strip().split()))\n\n"
            "def kth(A, B, k):\n"
            "    i = j = 0\n"
            "    while True:\n"
            "        if i == len(A): return B[j + k - 1]\n"
            "        if j == len(B): return A[i + k - 1]\n"
            "        if k == 1: return min(A[i], B[j])\n"
            "        step = k // 2\n"
            "        ai = A[i + step - 1] if i + step - 1 < len(A) else float('inf')\n"
            "        bi = B[j + step - 1] if j + step - 1 < len(B) else float('inf')\n"
            "        if ai < bi:\n"
            "            i += step\n"
            "        else:\n"
            "            j += step\n"
            "        k -= step\n\n"
            "def main():\n"
            "    n, m, k = read_ints()\n"
            "    A = read_ints()\n"
            "    B = read_ints()\n"
            "    print(kth(A, B, k))\n"
            "if __name__ == '__main__':\n"
            "    main()\n"
        )
        db.execute('''
            INSERT INTO problems (title, slug, difficulty, statement, input_format, output_format, starter_code)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            'K-th Element of Two Sorted Arrays',
            'kth-element-two-arrays',
            'hard',
            "Given two sorted arrays A and B and an integer k (1-indexed), return the k-th smallest element.",
            "n m k\\nA (n ints)\\nB (m ints)",
            "Single integer",
            starter2
        ))
        pid = db.execute('SELECT id FROM problems WHERE slug=?', ('kth-element-two-arrays',)).fetchone()['id']
        cases = [
            ("3 3 4\n1 3 8\n2 7 10\n", "7"),
            ("1 1 2\n1\n2\n", "2"),
            ("2 3 3\n1 2\n3 4 5\n", "3"),
            ("1 2 2\n100\n-1 1000\n", "100"),
        ]
        for i, (inp, out) in enumerate(cases):
            db.execute('INSERT INTO test_cases (problem_id, input_text, expected_output, is_hidden) VALUES (?,?,?,?)',
                       (pid, inp, out, 0 if i == 0 else 1))


# -----------------------------------------------------------------------------
# Auth Utilities
# -----------------------------------------------------------------------------
def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


# -----------------------------------------------------------------------------
# AI Feedback (Round 1)
# -----------------------------------------------------------------------------
def get_ai_feedback(question, answer):
    prompt = f"""
    As an interview coach, provide concise feedback on this interview response (max 4-5 lines).

    Question: {question}
    Answer: {answer}

    Provide feedback in this format:
    Strengths: [1-2 strengths]
    Improvements: [2-3 specific improvements]
    Score: [a score from 1-10]

    Keep the feedback very concise and actionable.
    """
    try:
        if GENAI_ENABLED:
            model = genai.GenerativeModel('gemini-2.5-flash')
            response = model.generate_content(prompt)
            feedback_text = response.text.strip()
        else:
            raise RuntimeError("GENAI disabled")
        score_match = re.search(r'Score:\s*(\d+(?:\.\d+)?)', feedback_text)
        score = float(score_match.group(1)) if score_match else 7.0
        return feedback_text, score
    except Exception:
        return ("Strengths: Clear structure.\n"
                "Improvements: Add specifics and metrics; tighten language.\n"
                "Score: 7.0"), 7.0


# -----------------------------------------------------------------------------
# Code Runner (Python-only, separate process, isolated mode)
# -----------------------------------------------------------------------------
def run_python_code(code: str, input_text: str, timeout_sec: int = 3):
    banned = ['os.system', 'subprocess', 'socket', 'requests', 'open(']
    for b in banned:
        if b in code:
            return "", f"Use of '{b}' is not allowed.", 1
    with tempfile.TemporaryDirectory() as tmpd:
        script_path = os.path.join(tmpd, "main.py")
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)
        try:
            proc = subprocess.run(
                ["python", "-I", script_path],
                input=input_text.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_sec
            )
            stdout = proc.stdout.decode("utf-8").strip()
            stderr = proc.stderr.decode("utf-8").strip()
            return stdout, stderr, proc.returncode
        except subprocess.TimeoutExpired:
            return "", "Time Limit Exceeded", 124
        except Exception as e:
            return "", str(e), 1


# -----------------------------------------------------------------------------
# Core Pages (auth, profile, dashboard)
# -----------------------------------------------------------------------------
@app.route('/')
def index():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return render_template('index.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form['email'].strip()
        password = request.form['password']
        db = get_db()
        user = db.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
        if user and user['password'] != 'google_oauth' and check_password_hash(user['password'], password):
            session['user_id'] = user['id']
            session['user_name'] = user['name']
            session['user_email'] = user['email']
            flash('Login successful!')
            return redirect(url_for('dashboard'))
        elif user and user['password'] == 'google_oauth':
            flash('Use Google sign-in for this account.')
        else:
            flash('Invalid email or password')
    return render_template('login.html')

@app.route('/login/google')
def google_login():
    redirect_uri = url_for('google_callback', _external=True)
    return oauth.google.authorize_redirect(redirect_uri)

@app.route('/google/callback')
def google_callback():
    try:
        token = oauth.google.authorize_access_token()
        userinfo = token.get('userinfo')
        if userinfo:
            email = userinfo['email']
            name = userinfo.get('name', '')
            db = get_db()
            user = db.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
            if not user:
                db.execute(
                    "INSERT INTO users (email, name, password) VALUES (?, ?, ?)",
                    (email, name, 'google_oauth')
                )
                db.commit()
                user = db.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
            session['user_id'] = user['id']
            session['user_name'] = user['name']
            session['user_email'] = user['email']
            flash('Successfully logged in with Google!', 'success')
            return redirect(url_for('dashboard'))
        else:
            flash('Failed to get user information from Google.', 'error')
            return redirect(url_for('login'))
    except Exception as e:
        print(f"Google OAuth Error: {str(e)} ({type(e).__name__})")
        flash('Unable to sign in with Google.', 'error')
        return redirect(url_for('login'))

@app.route('/login/github')
def github_login():
    redirect_uri = url_for('github_callback', _external=True)
    return oauth.github.authorize_redirect(redirect_uri)

@app.route('/github/callback')
def github_callback():
    try:
        token = oauth.github.authorize_access_token()
        resp = oauth.github.get('user', token=token)
        profile = resp.json()

        email = profile.get("email")
        if not email:
            # GitHub sometimes hides email → fetch from /emails API
            emails_resp = oauth.github.get('user/emails', token=token)
            emails = emails_resp.json()
            for e in emails:
                if e.get("primary") and e.get("verified"):
                    email = e.get("email")
            if not email:
                flash("GitHub did not provide an email. Please add a public email on GitHub.", "error")
                return redirect(url_for("login"))

        name = profile.get("name") or profile.get("login") or "GitHub User"

        db = get_db()
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

        if not user:
            db.execute(
                "INSERT INTO users (email, name, password) VALUES (?, ?, ?)",
                (email, name, "github_oauth")
            )
            db.commit()
            user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

        session["user_id"] = user["id"]
        session["user_name"] = user["name"]
        session["user_email"] = user["email"]

        flash("Logged in with GitHub!", "success")
        return redirect(url_for("dashboard"))

    except Exception as e:
        print("GitHub OAuth Error:", e)
        flash("GitHub login failed.", "error")
        return redirect(url_for("login"))


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        email = request.form['email'].strip()
        name = request.form['name'].strip()
        password = request.form['password']
        db = get_db()
        existing_user = db.execute('SELECT id FROM users WHERE email = ?', (email,)).fetchone()
        if not (email.endswith('gmail.com') or email.endswith('apsit.edu.in')):
            flash('Please enter a valid email address')
            return redirect(url_for('register'))
        if existing_user:
            flash('Email already exists')
            return redirect(url_for('register'))
        pw_regex = r'^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[@$!%*?&]).{8,}$'
        if not re.match(pw_regex, password):
            flash('Password must be at least 8 chars, include uppercase, lowercase, number, and special char')
            return redirect(url_for('register'))
        hashed_password = generate_password_hash(password)
        db.execute('INSERT INTO users (email, name, password) VALUES (?, ?, ?)', (email, name, hashed_password))
        db.commit()
        user = db.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
        session['user_id'] = user['id']; session['user_name'] = user['name']; session['user_email'] = user['email']
        flash('Registration successful!', 'success')
        return redirect(url_for('dashboard'))
    return render_template('register.html')

@app.route('/profile')
def profile():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id = ?', (session['user_id'],)).fetchone()
    if not user:
        return redirect(url_for('login'))
    full_name = user['full_name'] if (user['full_name'] or '') else user['name']
    bio = user['bio'] if (user['bio'] or '') else 'Not Provided'
    return render_template('profile.html', user=user, full_name=full_name, bio=bio)

@app.route('/profileedit', methods=['GET', 'POST'])
@login_required
def edit_profile():
    userid = session.get('user_id')
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id = ?', (userid,)).fetchone()
    if not user:
        return redirect(url_for('login'))
    if request.method == 'POST':
        fullname = request.form.get('fullname', '').strip()
        bio = request.form.get('bio', '').strip()
        if not fullname:
            flash("Full name cannot be empty", "error")
            return redirect(url_for('edit_profile'))
        profile_photo = request.files.get('profile_photo')
        photo_path = user['profile_photo_path']
        if profile_photo and profile_photo.filename:
            upload_folder = os.path.join('static', 'profile_photos')
            os.makedirs(upload_folder, exist_ok=True)
            filename = secure_filename(profile_photo.filename)
            new_path = os.path.join(upload_folder, filename)
            profile_photo.save(new_path)
            photo_path = f"profile_photos/{filename}"
        db.execute('UPDATE users SET name=?, full_name=?, bio=?, profile_photo_path=? WHERE id=?',
                   (fullname, fullname, bio, photo_path, userid))
        db.commit()
        session['user_name'] = fullname
        flash("Profile updated successfully!", "success")
        return redirect(url_for('dashboard'))
    return render_template('edit_profile.html', user=user)

@app.route('/dashboard')
@login_required
def dashboard():
    db = get_db()
    user = db.execute('SELECT full_name, name, profile_photo_path FROM users WHERE id=?', (session['user_id'],)).fetchone()
    user_name = user['full_name'] if (user and user['full_name']) else (user['name'] if user else 'User')
    profile_photo = user['profile_photo_path'] if (user and user['profile_photo_path']) else None
    interview_count = db.execute('SELECT COUNT(*) as c FROM interviews WHERE user_id=?', (session['user_id'],)).fetchone()['c']
    latest_round1 = db.execute('''
        SELECT id FROM interviews
        WHERE user_id=? AND interview_type='round1'
        ORDER BY created_at DESC LIMIT 1
    ''', (session['user_id'],)).fetchone()
    avg_score = 0
    if latest_round1:
        rid = latest_round1['id']
        scores = [r['score'] for r in db.execute('SELECT score FROM responses WHERE interview_id=? ORDER BY created_at', (rid,)).fetchall()]
        if scores:
            avg_score = round(sum(scores)/len(scores), 1)
    recent_interviews = db.execute('''
        SELECT id, interview_type, difficulty, created_at
        FROM interviews WHERE user_id=?
        ORDER BY created_at DESC LIMIT 5
    ''', (session['user_id'],)).fetchall()
    return render_template('dashboard.html',
                           user_name=user_name,
                           profile_photo=profile_photo,
                           interview_count=interview_count,
                           avg_score=avg_score,
                           recent_interviews=recent_interviews)


# -----------------------------------------------------------------------------
# Forgot Password Flow
# -----------------------------------------------------------------------------
@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        email = request.form['email']
        db = get_db()
        user = db.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
        if not user:
            flash('Email not registered')
            return redirect(url_for('forgot_password'))
        otp = random.randint(100000, 999999)
        session['reset_email'] = email
        session['otp'] = str(otp)
        send_otp_email(email, otp)
        flash('OTP has been sent to your email address')
        return redirect(url_for('otp_verification'))
    return render_template('forgot_password.html')

def send_otp_email(recipient, otp):
    email_username = os.getenv('EMAIL_USERNAME')
    email_password = os.getenv('EMAIL_PASSWORD')
    if not email_username or not email_password:
        print("WARNING: EMAIL_USERNAME/EMAIL_PASSWORD not set; skipping SMTP send.")
        return
    msg = MIMEText(f"Your SkillMentor password reset OTP is: {otp}")
    msg['Subject'] = 'SkillMentor Password Reset OTP'
    msg['From'] = email_username
    msg['To'] = recipient
    with smtplib.SMTP('smtp.gmail.com', 587) as server:
        server.starttls()
        server.login(email_username, email_password)
        server.sendmail(msg['From'], [msg['To']], msg.as_string())

@app.route('/otp-verification', methods=['GET', 'POST'])
def otp_verification():
    if 'reset_email' not in session:
        return redirect(url_for('forgot_password'))
    if request.method == 'POST':
        user_otp = request.form['otp']
        if user_otp == session.get('otp'):
            flash('OTP verified successfully')
            session.pop('otp', None)
            return redirect(url_for('captcha_page'))
        else:
            flash('Incorrect OTP. Try again.')
            return redirect(url_for('otp_verification'))
    return render_template('otp.html')

@app.route('/captcha', methods=['GET', 'POST'])
def captcha_page():
    if 'reset_email' not in session:
        return redirect(url_for('forgot_password'))
    if request.method == 'POST':
        user_captcha = request.form['captcha']
        if user_captcha == session.get('captcha_value'):
            return redirect(url_for('new_password'))
        else:
            flash('Captcha incorrect. Try again.')
            return redirect(url_for('captcha_page'))
    a = random.randint(1, 10); b = random.randint(1, 10)
    session['captcha_value'] = str(a + b)
    return render_template('captcha.html', captcha_question=f"{a} + {b} = ?")

@app.route('/new-password', methods=['GET', 'POST'])
def new_password():
    if 'reset_email' not in session:
        return redirect(url_for('forgot_password'))
    if request.method == 'POST':

        password = request.form['password']
        confirm_password = request.form['confirm_password']
        pw_regex = r'^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[^A-Za-z0-9]).{8,}$'
        if password != confirm_password:
            flash('Passwords do not match')
            return redirect(url_for('new_password'))
        if not re.match(pw_regex, password):
            flash('Password must be at least 8 characters, include uppercase, lowercase, number, and special character')
            return redirect(url_for('new_password'))
        hashed_password = generate_password_hash(password)
        db = get_db()
        db.execute('UPDATE users SET password = ? WHERE email = ?', (hashed_password, session['reset_email']))
        db.commit()
        session.pop('reset_email', None)
        flash('Password updated successfully! Please login.')
        return redirect(url_for('login'))
    return render_template('new_password.html')


# -----------------------------------------------------------------------------
# Resume Upload (still available)
# -----------------------------------------------------------------------------
@app.route('/resume_upload', methods=['GET', 'POST'])
@login_required
def resume_upload():
    if request.method == 'POST':
        if 'resume' not in request.files:
            flash('No file selected')
            return redirect(request.url)
        file = request.files['resume']
        if file.filename == '':
            flash('No selected file')
            return redirect(request.url)
        if not allowed_file(file.filename):
            flash('Unsupported file type. Please upload PDF or DOCX.')
            return redirect(request.url)
        upload_folder = app.config['UPLOAD_FOLDER']
        os.makedirs(upload_folder, exist_ok=True)
        file_path = os.path.join(upload_folder, secure_filename(file.filename))
        file.save(file_path)
        try:
            resume_content = extract_text_from_resume(file_path)
            if not resume_content.strip():
                flash("Cannot read resume content. Please upload a valid PDF or DOCX.")
                return redirect(request.url)
            flash('Resume uploaded and parsed!')
            return redirect(url_for('dashboard'))
        except Exception:
            flash('Error processing resume.')
            return redirect(request.url)
    return render_template('resume_upload.html')

def extract_text_from_resume(file_path):
    ext = file_path.rsplit('.', 1)[1].lower()
    text = ""
    if ext == 'pdf':
        with open(file_path, 'rb') as f:
            reader = PyPDF2.PdfReader(f)
            for page in reader.pages:
                text += (page.extract_text() or "") + "\n"
    elif ext in ['doc', 'docx']:
        d = docx.Document(file_path)
        for para in d.paragraphs:
            text += para.text + "\n"
    return text


# -----------------------------------------------------------------------------
# Interview Entry & Round 1 (Personal)
# -----------------------------------------------------------------------------
ROUND1_QUESTIONS = [
    "Tell me about yourself.",
    "What are your hobbies?",
    "Which skill do you want to develop the most?",
    "What motivates you in life?",
    "Describe a proud moment from your journey.",
    "What is one weakness you are working on?",
    "How do you handle stress?",
    "What kind of people do you prefer working with?",
    "What do you want to achieve in the next 2 years?",
    "Why should we select you?"
]

@app.route('/interview')
@login_required
def interview_entry():
    return render_template('interview_entry.html')  # shows the 2-round flow & "Start"

@app.route('/round1')
@login_required
def round1_home():
    return render_template('round1_home.html')  # "Start Round 1" button

@app.route('/start_round1')
@login_required
def start_round1():
    db = get_db()
    cur = db.execute('INSERT INTO interviews (user_id, interview_type, difficulty) VALUES (?,?,?)',
                     (session['user_id'], 'round1', 'personal'))
    db.commit()
    session['round1_interview_id'] = cur.lastrowid
    session['round1_index'] = 0
    session['round1_scores'] = []
    return render_template('round1.html',
                           question=ROUND1_QUESTIONS[0],
                           q_no=1,
                           total=len(ROUND1_QUESTIONS))

@app.route('/round1_next', methods=['POST'])
@login_required
def round1_next():
    data = request.json or {}
    answer = data.get('answer', '').strip()
    idx = session.get('round1_index', 0)
    interview_id = session.get('round1_interview_id')

    if idx >= len(ROUND1_QUESTIONS):
        return jsonify({'error': 'No more questions'})

    q = ROUND1_QUESTIONS[idx]
    feedback, score = get_ai_feedback(q, answer if answer else "(no answer)")
    session['round1_scores'].append(score)

    db = get_db()
    db.execute('''
        INSERT INTO responses (user_id, interview_id, question, answer, feedback, score)
        VALUES (?,?,?,?,?,?)
    ''', (session['user_id'], interview_id, q, answer or "(no answer)", feedback, score))
    db.commit()

    idx += 1
    session['round1_index'] = idx

    if idx >= len(ROUND1_QUESTIONS):
        scores = session.get('round1_scores', [])
        avg_score = round(sum(scores)/len(scores), 1) if scores else 0
        qualified = avg_score >= 7
        msg = "✅ Qualified for Round 2!" if qualified else "❌ Not Qualified"
        return jsonify({'completed': True, 'avg_score': avg_score, 'qualified': qualified, 'message': msg})

    return jsonify({'completed': False,
                    'question': ROUND1_QUESTIONS[idx],
                    'q_no': idx+1,
                    'feedback': feedback,
                    'score': score})


# -----------------------------------------------------------------------------
# Round 2 (Coding – Hard)
# -----------------------------------------------------------------------------
# -----------------------------------------------------------------------------
# NEW ROUND 2 – AI Generated LeetCode HARD Problems (3 Questions)
# -----------------------------------------------------------------------------

AI_PROBLEM_GENERATOR_PROMPT = """
Generate a coding interview problem similar to LeetCode Hard questions.

Output ONLY JSON like this:
{
 "title": "",
 "description": "",
 "difficulty": "Hard",
 "examples": [
   {"input": "", "output": ""}
 ],
 "starter_code": "",
 "solution_code": ""
}

Rules:
- Must be algorithmic (DP, graphs, trees, arrays, recursion, backtracking).
- Do NOT include markdown.
- Starter code MUST be real Python code.
- Solution code must be fully correct.
"""

AI_EVAL_PROMPT = """
You are a strict coding evaluator.

Compare the user's code vs correct solution.

Output ONLY JSON:
{
 "score": "",
 "feedback": "",
 "show_solution": ""
}

Rules:
- Score must be between 0 and 10.
- If code is correct → high score (8–10) and show_solution = "".
- If code is wrong → score below 5 and show_solution = correct code.
- Feedback must be short and helpful.
"""


import google.generativeai as genai


@app.route('/round2_ai')
@login_required
def round2_ai_home():
    return render_template("round2_ai_home.html")


@app.route('/round2_ai/start')
@login_required
def start_round2_ai():
    session['round2_ai_index'] = 0
    session['round2_ai_scores'] = []

    questions = []

    for _ in range(3):
        try:
            model = genai.GenerativeModel("gemini-2.5-flash")
            response = model.generate_content(AI_PROBLEM_GENERATOR_PROMPT)
            data = json.loads(response.text)
            questions.append(data)
        except Exception:
            pass

    session['round2_ai_questions'] = questions

    db = get_db()
    cur = db.execute(
        "INSERT INTO interviews (user_id, interview_type, difficulty) VALUES (?,?,?)",
        (session['user_id'], 'round2_ai', 'hard')
    )
    db.commit()
    session['round2_ai_interview_id'] = cur.lastrowid

    return redirect(url_for('round2_ai_question'))


@app.route('/round2_ai/question')
@login_required
def round2_ai_question():
    idx = session.get('round2_ai_index', 0)
    questions = session.get('round2_ai_questions', [])

    if idx >= len(questions):
        return redirect(url_for('round2_ai_complete'))

    return render_template(
        "round2_problem.html",
        q_no=idx + 1,
        total=len(questions),
        problem=questions[idx]
    )


@app.route('/round2_ai/submit', methods=['POST'])
@login_required
def round2_ai_submit():
    code = request.form.get("code", "")
    idx = session.get('round2_ai_index', 0)
    questions = session.get('round2_ai_questions', [])

    problem = questions[idx]

    correct_sol = problem["solution_code"]

    model = genai.GenerativeModel("gemini-2.5-flash")
    prompt = AI_EVAL_PROMPT.replace("USER_CODE", code).replace("CORRECT_CODE", correct_sol)
    response = model.generate_content(prompt)

    evaluation = json.loads(response.text)

    score = float(evaluation["score"])
    feedback = evaluation["feedback"]
    show_solution = evaluation["show_solution"]

    session['round2_ai_scores'].append(score)

    db = get_db()
    interview_id = session.get("round2_ai_interview_id")

    db.execute("""
        INSERT INTO responses (user_id, interview_id, question, answer, feedback, score)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (
        session['user_id'],
        interview_id,
        problem["title"],
        "(code omitted)",
        feedback + ("\n\nCorrect Solution:\n" + show_solution if show_solution else ""),
        score
    ))
    db.commit()

    session['round2_ai_index'] += 1

    if session['round2_ai_index'] >= len(questions):
        return redirect(url_for('round2_ai_complete'))

    return redirect(url_for('round2_ai_question'))


@app.route('/round2_ai/complete')
@login_required
def round2_ai_complete():
    scores = session.get('round2_ai_scores', [])
    avg = round(sum(scores) / len(scores), 1) if scores else 0
    return render_template("round2_ai_complete.html", avg=avg)




# -----------------------------------------------------------------------------
# Results / History / Batch / Certificate
# -----------------------------------------------------------------------------
@app.route('/results')
@login_required
def results():
    db = get_db()
    interview = db.execute('''
        SELECT * FROM interviews
        WHERE user_id = ?
        ORDER BY created_at DESC
        LIMIT 1
    ''', (session['user_id'],)).fetchone()
    if not interview:
        flash('No interview found.')
        return redirect(url_for('dashboard'))
    responses = db.execute('''
        SELECT r.question, r.answer, r.feedback, r.score, r.created_at
        FROM responses r
        WHERE r.interview_id = ? AND r.user_id = ?
        ORDER BY r.created_at
    ''', (interview['id'], session['user_id'])).fetchall()
    return render_template('result_detail.html', interview=interview, responses=responses)

@app.route('/history')
@login_required
def history():
    db = get_db()
    responses = db.execute('''
        SELECT r.id, r.question, r.answer, r.feedback, r.score,
               i.interview_type, i.difficulty, r.created_at
        FROM responses r
        JOIN interviews i ON r.interview_id = i.id
        WHERE r.user_id = ?
        ORDER BY r.created_at DESC
    ''', (session['user_id'],)).fetchall()
    return render_template('history.html', responses=responses)

@app.route('/delete_response/<int:response_id>', methods=['POST'])
@login_required
def delete_response(response_id):
    db = get_db()
    db.execute('DELETE FROM responses WHERE id = ? AND user_id = ?', (response_id, session['user_id']))
    db.commit()
    flash('Response deleted successfully!', 'success')
    return redirect(url_for('history'))

@app.route('/delete_all_history', methods=['POST'])
@login_required
def delete_all_history():
    db = get_db()
    db.execute('DELETE FROM responses WHERE user_id = ?', (session['user_id'],))
    db.commit()
    flash('All your history has been deleted!', 'success')
    return redirect(url_for('history'))

@app.route('/batch')
@login_required
def batch():
    db = get_db()
    latest = db.execute('SELECT id FROM interviews WHERE user_id=? ORDER BY created_at DESC LIMIT 1',
                        (session['user_id'],)).fetchone()
    avg_score = 0
    response_count = 0
    if latest:
        rid = latest['id']
        scores = [r['score'] for r in db.execute('SELECT score FROM responses WHERE interview_id=?', (rid,)).fetchall()]
        response_count = len(scores)
        avg_score = round(sum(scores)/len(scores), 1) if scores else 0
    if avg_score >= 8:
        user_batch = 'Gold'; color = 'gold'; medal = 'medals/gold.png'
    elif avg_score >= 5:
        user_batch = 'Silver'; color = 'silver'; medal = 'medals/silver.png'
    else:
        user_batch = 'Bronze'; color = 'bronze'; medal = 'medals/bronze.png'
    return render_template('batch.html',
                           user_batch=user_batch, color=color,
                           avg_score=avg_score, response_count=response_count,
                           user_name=session.get('user_name', 'User'),
                           medal_img=url_for('static', filename=medal))

@app.route('/generate_certificate', methods=['POST'])
@login_required
def generate_certificate():
    data = request.get_json() or {}
    batch = data.get('batch')
    avg_score = data.get('avg_score', 0)
    db = get_db()
    user = db.execute('SELECT full_name, name FROM users WHERE id=?', (session['user_id'],)).fetchone()
    user_name = (user['full_name'] or user['name']) if user else 'User'
    try:
        cert_dir = 'static/certificates'; os.makedirs(cert_dir, exist_ok=True)
        safe_name = "".join(c if c.isalnum() else "_" for c in user_name) or "user"
        filename = f"{safe_name}_{batch}_certificate.pdf"
        cert_path = os.path.join(cert_dir, filename)

        logo_path = 'static/robot_logo.png'
        certified_seal_path = 'static/certified_seal.png'

        font_path = 'static/fonts/GreatVibes-Regular.ttf'
        if os.path.exists(font_path):
            pdfmetrics.registerFont(TTFont('GreatVibes', font_path))

        batch_lower = (batch or '').lower()
        if batch_lower == 'gold':
            accent_color = colors.HexColor("#d4af37")
        elif batch_lower == 'silver':
            accent_color = colors.HexColor("#c0c0c0")
        else:
            accent_color = colors.HexColor("#cd7f32")

        c = pdf_canvas.Canvas(cert_path, pagesize=letter)
        width, height = letter

        c.setFillColor(colors.HexColor("#f9f9f7"))
        c.rect(0, 0, width, height, fill=1, stroke=0)
        c.setStrokeColor(colors.HexColor("#eeeeeb"))
        c.setLineWidth(0.2)
        for y in range(0, int(height), 6):
            c.line(0, y, width, y)

        c.setFillColor(colors.Color(1, 1, 1, alpha=0.7))
        c.rect(0.3 * inch, 0.3 * inch, width - 0.6 * inch, height - 0.6 * inch, fill=1, stroke=0)

        c.setStrokeColor(accent_color); c.setLineWidth(6)
        c.roundRect(0.4 * inch, 0.4 * inch, width - 0.8 * inch, height - 0.8 * inch, 28)

        c.setStrokeColor(accent_color); c.setLineWidth(2)
        # Decorative curves omitted for brevity

        if os.path.exists(logo_path):
            c.setFillColor(colors.grey)
            c.drawImage(logo_path, 0.6 * inch + 2, height - 1.6 * inch - 2, width=1.4 * inch, height=1.4 * inch, mask='auto', preserveAspectRatio=True)
            c.setFillColor(colors.white)
            c.drawImage(logo_path, 0.6 * inch, height - 1.6 * inch, width=1.4 * inch, height=1.4 * inch, mask='auto', preserveAspectRatio=True)

        title_x = width / 2; title_y = height - 2.1 * inch
        c.setFont("Times-Bold", 34); c.setFillColor(colors.grey)
        c.drawCentredString(title_x + 2, title_y - 2, "Certificate of Achievement")
        c.setFillColor(colors.HexColor("#22223b"))
        c.drawCentredString(title_x, title_y, "Certificate of Achievement")

        if os.path.exists(certified_seal_path):
            c.drawImage(certified_seal_path, width - 1.9 * inch, height - 1.9 * inch, width=1.2 * inch, height=1.2 * inch, mask='auto', preserveAspectRatio=True)

        c.setFont("Times-Roman", 18); c.setFillColor(colors.HexColor("#22223b"))
        c.drawCentredString(title_x, height - 2.85 * inch, "This certificate is proudly presented to")

        user_name_x = width / 2; user_name_y = height - 3.65 * inch
        try:
            c.setFont("GreatVibes", 40)
        except:
            c.setFont("Times-BoldItalic", 28)
        c.setFillColor(colors.grey); c.drawCentredString(user_name_x + 2, user_name_y - 2, user_name)
        c.setFillColor(accent_color); c.drawCentredString(user_name_x, user_name_y, user_name)

        c.setStrokeColor(accent_color); c.setLineWidth(4)
        c.line(width / 2 - 2.3 * inch, height - 4.0 * inch, width / 2 + 2.3 * inch, height - 4.0 * inch)

        styles = getSampleStyleSheet()
        styleN = ParagraphStyle('Center', parent=styles['Normal'], fontName="Times-Roman", fontSize=16, leading=22, alignment=1, textColor=colors.HexColor("#22223b"))
        paragraph_html = (f"<br/>Congratulations <b>{user_name}</b>!<br/><br/>"
                          f"You have achieved <b>{(batch or '').title()} Badge</b> status.<br/>"
                          f"Average Score: <b>{avg_score}/10</b>.<br/>"
                          "<br/><b>Keep striving for success!</b>")
        paragraph = Paragraph(paragraph_html, styleN)
        frame = Frame(1.3 * inch, height / 2 - 1.0 * inch, width - 2.6 * inch, 2.5 * inch, showBoundary=0)
        frame.addFromList([paragraph], c)

        c.save()
        return send_file(cert_path, as_attachment=True, download_name=filename, mimetype='application/pdf')
    except Exception as e:
        print(f"Error: {e}")
        return jsonify({'error': str(e)}), 500


# -----------------------------------------------------------------------------
# Logout
# -----------------------------------------------------------------------------
@app.route('/logout')
@login_required
def logout():
    session.clear()
    return redirect(url_for('index'))


# -----------------------------------------------------------------------------
# Admin: Add Problems (optional)
# -----------------------------------------------------------------------------
@app.route('/admin/add_problem', methods=['GET', 'POST'])
@login_required
def add_problem():
    if session['user_id'] != 1:
        return "Admin only", 403
    if request.method == 'POST':
        data = request.form
        db = get_db()
        db.execute('''
            INSERT INTO problems (title, slug, difficulty, statement, input_format, output_format, starter_code)
            VALUES (?,?,?,?,?,?,?)
        ''', (data['title'], data['slug'], data.get('difficulty','hard'), data['statement'],
              data['input_format'], data['output_format'], data['starter_code']))
        pid = db.execute('SELECT id FROM problems WHERE slug=?', (data['slug'],)).fetchone()['id']
        cases = json.loads(data.get('cases_json','[]'))
        for cse in cases:
            db.execute('INSERT INTO test_cases (problem_id, input_text, expected_output, is_hidden) VALUES (?,?,?,?)',
                       (pid, cse['input_text'], cse['expected_output'], 1 if cse.get('is_hidden', True) else 0))
        db.commit()
        flash('Problem added')
        return redirect(url_for('dashboard'))
    return render_template('admin_add_problem.html')


# -----------------------------------------------------------------------------
# Bootstrap DB
# -----------------------------------------------------------------------------
init_db()

if __name__ == "__main__":
    # For local dev with self-signed certs; adjust as needed in production
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
