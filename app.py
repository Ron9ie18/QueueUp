from flask import Flask, render_template, request, redirect, url_for, session, send_file, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
import sqlite3
import qrcode
from io import BytesIO
import os
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY") 

def get_db_connection():
    conn = sqlite3.connect('database.db')
    conn.row_factory = sqlite3.Row 
    return conn

@app.before_request
def init_db():
    conn = sqlite3.connect('database.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS businesses
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                  name TEXT, 
                  email TEXT UNIQUE, 
                  password TEXT)''')
    # ADDED: ticket_number column for business-specific counting
    c.execute('''CREATE TABLE IF NOT EXISTS queue
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                  business_id INTEGER,
                  ticket_number INTEGER,
                  name TEXT, 
                  phone TEXT, 
                  status TEXT,
                  FOREIGN KEY(business_id) REFERENCES businesses(id))''')
    conn.commit()
    conn.close()

@app.route('/')
def landing(): return render_template('index.html')

# --- AUTHENTICATION ROUTES ---
@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        name, email = request.form['name'], request.form['email']
        password = generate_password_hash(request.form['password'])
        conn = get_db_connection()
        try:
            conn.execute("INSERT INTO businesses (name, email, password) VALUES (?, ?, ?)", (name, email, password))
            conn.commit()
        except sqlite3.IntegrityError:
            return "Email already exists!"
        finally:
            conn.close()
        return redirect(url_for('login'))
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email, password = request.form['email'], request.form['password']
        conn = get_db_connection()
        business = conn.execute("SELECT * FROM businesses WHERE email = ?", (email,)).fetchone()
        conn.close()
        if business and check_password_hash(business['password'], password):
            session['business_id'] = business['id']
            session['business_name'] = business['name']
            return redirect(url_for('dashboard'))
        return "Invalid credentials!"
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('landing'))

# --- DASHBOARD UI ---
@app.route('/dashboard')
def dashboard():
    if 'business_id' not in session: return redirect(url_for('login'))
    return render_template('dashboard.html', b_name=session['business_name'], b_id=session['business_id'])

# --- ACTIONS ---
@app.route('/call_next', methods=['POST'])
def call_next():
    if 'business_id' not in session: return redirect(url_for('login'))
    conn = get_db_connection()
    next_person = conn.execute("SELECT id FROM queue WHERE status='waiting' AND business_id=? ORDER BY id ASC LIMIT 1", (session['business_id'],)).fetchone()
    if next_person:
        conn.execute("UPDATE queue SET status='served' WHERE id=?", (next_person['id'],))
        conn.commit()
    conn.close()
    return "Success"

@app.route('/skip/<int:ticket_id>', methods=['POST'])
def skip(ticket_id):
    if 'business_id' not in session: return redirect(url_for('login'))
    conn = get_db_connection()
    conn.execute("UPDATE queue SET status='skipped' WHERE id=?", (ticket_id,))
    conn.commit()
    conn.close()
    return "Success"

# --- CUSTOMER UI ---
@app.route('/join/<int:business_id>', methods=['GET', 'POST'])
def join(business_id):
    conn = get_db_connection()
    business = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
    if not business: return "Business not found!"
    
    # Session Recovery: If they already joined, send them straight to their ticket
    if 'my_ticket_id' in session and request.method == 'GET':
        ticket = conn.execute("SELECT * FROM queue WHERE id=?", (session['my_ticket_id'],)).fetchone()
        if ticket and ticket['status'] == 'waiting' and ticket['business_id'] == business_id:
            conn.close()
            return redirect(url_for('ticket', ticket_id=session['my_ticket_id']))

    if request.method == 'POST':
        name, phone = request.form['name'], request.form['phone']
        
        # Calculate business-specific ticket number
        cur = conn.cursor()
        cur.execute("SELECT MAX(ticket_number) as max_num FROM queue WHERE business_id=?", (business_id,))
        row = cur.fetchone()
        next_num = 1 if row['max_num'] is None else row['max_num'] + 1
        
        cur.execute("INSERT INTO queue (business_id, ticket_number, name, phone, status) VALUES (?, ?, ?, ?, 'waiting')", (business_id, next_num, name, phone))
        conn.commit()
        
        cur.execute("SELECT id FROM queue WHERE status='waiting' AND business_id=? ORDER BY id DESC LIMIT 1", (business_id,))
        ticket_id = cur.fetchone()['id']
        conn.close()
        
        session['my_ticket_id'] = ticket_id # Save session to their phone
        return redirect(url_for('ticket', ticket_id=ticket_id))
        
    waiting_count = conn.execute("SELECT COUNT(*) as count FROM queue WHERE status='waiting' AND business_id=?", (business_id,)).fetchone()['count']
    conn.close()
    return render_template('join.html', show_ticket=False, waiting_count=waiting_count, business=business)

@app.route('/ticket/<int:ticket_id>')
def ticket(ticket_id):
    conn = get_db_connection()
    me = conn.execute("SELECT * FROM queue WHERE id = ?", (ticket_id,)).fetchone()
    conn.close()
    return render_template('join.html', show_ticket=True, ticket=me)

@app.route('/leave')
def leave():
    if 'my_ticket_id' in session:
        ticket_id = session['my_ticket_id']
        
        conn = get_db_connection()
        # 1. Find out which business they were at before we delete their data
        ticket = conn.execute("SELECT business_id FROM queue WHERE id=?", (ticket_id,)).fetchone()
        
        # 2. Update their status so they vanish from the dashboard
        conn.execute("UPDATE queue SET status='left' WHERE id=?", (ticket_id,))
        conn.commit()
        conn.close()
        
        # 3. Delete the customer cookie from their phone
        session.pop('my_ticket_id', None)
        
        # 4. Redirect them back to the exact clinic they were just at
        if ticket:
            return redirect(url_for('join', business_id=ticket['business_id']))
            
    # Fallback in case something goes wrong
    return redirect(url_for('landing'))

# --- AJAX APIs (The Silent Fetchers) ---
@app.route('/api/status/<int:ticket_id>')
def api_status(ticket_id):
    conn = get_db_connection()
    me = conn.execute("SELECT * FROM queue WHERE id = ?", (ticket_id,)).fetchone()
    
    # --- ADDED SAFETY CHECK ---
    # If the business owner clicked "Reset Queue" and wiped this ticket
    if me is None:
        conn.close()
        return jsonify({"status": "deleted", "ahead": 0, "wait_time": 0})
    # --------------------------
        
    ahead = conn.execute("SELECT COUNT(*) as count FROM queue WHERE status='waiting' AND business_id=? AND id < ?", (me['business_id'], ticket_id)).fetchone()['count']
    conn.close()
    return jsonify({"status": me['status'], "ahead": ahead, "wait_time": (ahead * 3) + 2})

@app.route('/api/dashboard_data')
def api_dashboard_data():
    if 'business_id' not in session: return jsonify({"error": "Unauthorized"})
    b_id = session['business_id']
    conn = get_db_connection()
    queue = conn.execute("SELECT * FROM queue WHERE status='waiting' AND business_id=? ORDER BY id ASC", (b_id,)).fetchall()
    served_count = conn.execute("SELECT COUNT(*) as count FROM queue WHERE status='served' AND business_id=?", (b_id,)).fetchone()['count']
    conn.close()
    
    q_list = [{"id": q['id'], "t_num": q['ticket_number'], "name": q['name'], "phone": q['phone']} for q in queue]
    return jsonify({"queue": q_list, "served_count": served_count})

@app.route('/reset_queue', methods=['POST'])
def reset_queue():
    if 'business_id' not in session: return redirect(url_for('login'))
    
    conn = get_db_connection()
    # This deletes ONLY the queue data for the logged-in business
    conn.execute("DELETE FROM queue WHERE business_id=?", (session['business_id'],))
    conn.commit()
    conn.close()
    
    return "Success"


# --- QR CODE GENERATOR ---
@app.route('/qr/<int:business_id>')
def generate_qr(business_id):
    join_url = f"{request.host_url}join/{business_id}" # Update to your local IP later if testing on phone
    img = qrcode.make(join_url)
    buf = BytesIO()
    img.save(buf)
    buf.seek(0)
    return send_file(buf, mimetype='image/png')

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)