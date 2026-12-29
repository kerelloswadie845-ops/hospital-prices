import streamlit as st
import psycopg2
import psycopg2.pool
import pandas as pd
import re
import uuid
import json
from datetime import datetime
from difflib import SequenceMatcher

from excel_export import build_invoice_excel


# ==================== الاتصال بقاعدة البيانات (تجمع اتصالات على مستوى العملية) ====================
_CONNECTION_POOL = None


def get_connection_pool():
    global _CONNECTION_POOL
    if _CONNECTION_POOL is None:
        _CONNECTION_POOL = psycopg2.pool.ThreadedConnectionPool(
            minconn=2,
            maxconn=20,
            dsn=st.secrets["database"]["url"],
            options='-c client_encoding=UTF8'
        )
    return _CONNECTION_POOL


class _PooledConnection:
    """يُرجع الاتصال للتجمع بدل ما يتقفل، عشان الدوال القديمة تشتغل بدون تعديل."""
    def __init__(self, pool, conn):
        self._pool = pool
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self):
        self._pool.putconn(self._conn)


def get_db_connection():
    pool = get_connection_pool()
    conn = pool.getconn()
    conn.set_client_encoding('UTF8')
    return _PooledConnection(pool, conn)


# ==================== نظام رسائل التأكيد (Flash Messages) ====================
def flash_success(msg):
    st.session_state['flash_msg'] = ('success', msg)

def flash_error(msg):
    st.session_state['flash_msg'] = ('error', msg)

def flash_warning(msg):
    st.session_state['flash_msg'] = ('warning', msg)

def display_flash():
    if 'flash_msg' in st.session_state:
        msg_type, msg_text = st.session_state['flash_msg']
        if msg_type == 'success':
            st.success(msg_text)
        elif msg_type == 'error':
            st.error(msg_text)
        elif msg_type == 'warning':
            st.warning(msg_text)
        del st.session_state['flash_msg']


# ==================== التأكد من وجود الجداول ====================
def ensure_tables_exist():
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute('''CREATE TABLE IF NOT EXISTS company_item_discounts (company_id INTEGER REFERENCES companies(id), item_key TEXT NOT NULL, discount_percent REAL NOT NULL DEFAULT 0, PRIMARY KEY (company_id, item_key))''')
        cur.execute('''CREATE TABLE IF NOT EXISTS company_c_arm_prices (company_id INTEGER REFERENCES companies(id), item_name TEXT NOT NULL, price REAL NOT NULL DEFAULT 0, PRIMARY KEY (company_id, item_name))''')
        cur.execute('''CREATE TABLE IF NOT EXISTS company_inpatient_prices (company_id INTEGER REFERENCES companies(id), inpatient_id INTEGER REFERENCES inpatient_services(id), room_price REAL NOT NULL DEFAULT 0, medical_supervision REAL NOT NULL DEFAULT 0, nursing_care REAL NOT NULL DEFAULT 0, PRIMARY KEY (company_id, inpatient_id))''')
        cur.execute('''CREATE TABLE IF NOT EXISTS company_surgery_category_prices (company_id INTEGER REFERENCES companies(id), category_id INTEGER REFERENCES surgery_categories(id), surgeon_fee REAL NOT NULL DEFAULT 0, room_fee REAL NOT NULL DEFAULT 0, PRIMARY KEY (company_id, category_id))''')
        cur.execute('''CREATE TABLE IF NOT EXISTS inpatient_settings (id SERIAL PRIMARY KEY, setting_key TEXT UNIQUE NOT NULL, setting_value REAL NOT NULL, description TEXT)''')
        cur.execute('''CREATE TABLE IF NOT EXISTS c_arm_prices (id SERIAL PRIMARY KEY, item_name TEXT UNIQUE NOT NULL, price REAL NOT NULL DEFAULT 0)''')
        cur.execute('''CREATE TABLE IF NOT EXISTS consultation_prices (company_id INTEGER PRIMARY KEY REFERENCES companies(id), price REAL NOT NULL DEFAULT 0)''')
        cur.execute('''CREATE TABLE IF NOT EXISTS company_service_percent (company_id INTEGER PRIMARY KEY REFERENCES companies(id), service_percent REAL NOT NULL DEFAULT 20)''')
        cur.execute('''CREATE TABLE IF NOT EXISTS care_invoice_drafts (
            name TEXT PRIMARY KEY,
            company_name TEXT,
            payload JSONB NOT NULL,
            updated_at TIMESTAMP NOT NULL DEFAULT NOW()
        )''')
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ خطأ في إنشاء الجداول: {e}")
    finally:
        cur.close()
        conn.close()


# ==================== حفظ فواتير العناية (مسودات) ====================
def save_care_invoice_draft(name, company_name, payload):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('''INSERT INTO care_invoice_drafts (name, company_name, payload, updated_at)
                       VALUES (%s,%s,%s,NOW())
                       ON CONFLICT (name) DO UPDATE SET company_name=EXCLUDED.company_name, payload=EXCLUDED.payload, updated_at=NOW()''',
                    (name, company_name, json.dumps(payload, ensure_ascii=False)))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم حفظ الفاتورة"
    except Exception as e:
        conn.rollback(); return False, f"❌ {e}"
    finally:
        cur.close(); conn.close()


@st.cache_data(ttl=30)
def list_care_invoice_drafts():
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute("SELECT name, company_name, to_char(updated_at, 'YYYY-MM-DD HH24:MI') FROM care_invoice_drafts ORDER BY updated_at DESC")
    rows = cur.fetchall(); cur.close(); conn.close(); return rows


def load_care_invoice_draft(name):
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT company_name, payload FROM care_invoice_drafts WHERE name=%s', (name,))
    row = cur.fetchone(); cur.close(); conn.close()
    if not row:
        return None
    payload = row[1] if isinstance(row[1], dict) else json.loads(row[1])
    return {'company_name': row[0], 'payload': payload}


def delete_care_invoice_draft(name):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('DELETE FROM care_invoice_drafts WHERE name=%s', (name,))
        conn.commit(); st.cache_data.clear(); return True
    except Exception:
        conn.rollback(); return False
    finally:
        cur.close(); conn.close()


# ==================== قائمة بنود القسم الداخلي ====================
INPATIENT_DISCOUNT_ITEMS = {
    'room_stay': '🛏️ الإقامة (الغرفة)', 'supervision': '👨‍⚕️ الإشراف الطبي', 'nursing': '💉 التمريض المركّز',
    'surgeon': '👨‍⚕️ اتعاب الجراح', 'anesthesia': '💉 التخدير', 'assistant': '🩺 مساعد الجراح',
    'room_operation': '🏥 فتح غرفة العمليات', 'consultation': '💬 التشاور', 'labs': '🧪 التحاليل',
    'plates': '🔩 شرائح ومسامير', 'scope': '🔬 المنظار', 'c_arm': '🩻 السي آرم',
    'supplies': '📦 المستلزمات', 'meds': '💊 الأدوية',
}


# ==================== دوال القراءة (مع الكاش للسرعة) ====================
@st.cache_data(ttl=600)
def get_all_companies():
    conn = get_db_connection(); df = pd.read_sql_query('SELECT id, name, contract_notes FROM companies ORDER BY name', conn); conn.close(); return df

@st.cache_data(ttl=600)
def get_all_categories():
    conn = get_db_connection(); df = pd.read_sql_query('SELECT id, name FROM categories ORDER BY name', conn); conn.close(); return df

@st.cache_data(ttl=600)
def get_all_services():
    conn = get_db_connection(); df = pd.read_sql_query('SELECT id, name FROM services WHERE surgery_category_id IS NULL ORDER BY name', conn); conn.close(); return df

@st.cache_data(ttl=600)
def get_inpatient_services():
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT id, room_type, room_price, medical_supervision, nursing_care, companion_price FROM inpatient_services ORDER BY id')
    results = cur.fetchall(); cur.close(); conn.close(); return results

@st.cache_data(ttl=600)
def get_all_surgery_services():
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT s.id, s.name, sc.name AS category_name, sc.surgeon_fee, sc.room_fee FROM services s JOIN surgery_categories sc ON sc.id = s.surgery_category_id ORDER BY sc.name, s.name')
    results = cur.fetchall(); cur.close(); conn.close(); return results

@st.cache_data(ttl=600)
def get_all_inpatient_settings():
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT setting_key, setting_value, description FROM inpatient_settings ORDER BY id')
    results = cur.fetchall(); cur.close(); conn.close(); return results

@st.cache_data(ttl=600)
def get_all_surgery_categories():
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT id, name, surgeon_fee, room_fee FROM surgery_categories ORDER BY id')
    results = cur.fetchall(); cur.close(); conn.close(); return results

@st.cache_data(ttl=600)
def get_company_c_arm_prices(company_id):
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT item_name, price FROM c_arm_prices ORDER BY id'); default_items = cur.fetchall()
    cur.execute('SELECT item_name, price FROM company_c_arm_prices WHERE company_id = %s', (company_id,)); company_items = dict(cur.fetchall())
    cur.close(); conn.close()
    return [(item_name, company_items.get(item_name, default_price)) for item_name, default_price in default_items]

@st.cache_data(ttl=600)
def get_company_inpatient_price(company_id, inpatient_id):
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT room_price, medical_supervision, nursing_care FROM company_inpatient_prices WHERE company_id = %s AND inpatient_id = %s', (company_id, inpatient_id))
    result = cur.fetchone()
    if not result:
        cur.execute('SELECT room_price, medical_supervision, nursing_care FROM inpatient_services WHERE id = %s', (inpatient_id,))
        result = cur.fetchone()
    cur.close(); conn.close(); return result if result else (0, 0, 0)

@st.cache_data(ttl=600)
def get_company_surgery_category_price(company_id, category_id):
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT surgeon_fee, room_fee FROM company_surgery_category_prices WHERE company_id = %s AND category_id = %s', (company_id, category_id))
    result = cur.fetchone()
    if not result:
        cur.execute('SELECT surgeon_fee, room_fee FROM surgery_categories WHERE id = %s', (category_id,)); result = cur.fetchone()
    cur.close(); conn.close(); return result if result else (0, 0)

@st.cache_data(ttl=600)
def get_inpatient_setting(key):
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT setting_value FROM inpatient_settings WHERE setting_key = %s', (key,)); result = cur.fetchone()
    cur.close(); conn.close(); return result[0] if result else 0

@st.cache_data(ttl=600)
def get_consultation_price(company_id):
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT price FROM consultation_prices WHERE company_id = %s', (company_id,)); result = cur.fetchone()
    cur.close(); conn.close(); return result[0] if result else 0

@st.cache_data(ttl=60)
def get_all_company_discounts(company_id):
    if not company_id: return {}
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT item_key, discount_percent FROM company_item_discounts WHERE company_id = %s', (company_id,))
    results = cur.fetchall(); cur.close(); conn.close(); return {row[0]: row[1] for row in results}


@st.cache_data(ttl=60)
def get_company_category_discounts(company_id):
    """خصومات الملاحق (من صفحة إدارة الخصومات) - تُطبق على الخدمات حسب التصنيف."""
    if not company_id: return {}
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT category_id, discount_percent FROM discounts WHERE company_id = %s', (company_id,))
    rows = cur.fetchall(); cur.close(); conn.close()
    return {int(r[0]): float(r[1]) for r in rows}


@st.cache_data(ttl=60)
def get_company_service_prices_map(company_id):
    """خريطة أسعار خدمات الشركة {service_id: price} لإعادة تسعير البنود عند تغيير الشركة."""
    if not company_id: return {}
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT service_id, price FROM base_prices WHERE company_id = %s', (company_id,))
    rows = cur.fetchall(); cur.close(); conn.close()
    return {int(r[0]): float(r[1]) for r in rows}


@st.cache_data(ttl=60)
def get_company_service_percent(company_id):
    """نسبة الخدمة لشركة بعينها، والافتراضي من الإعدادات الثابتة لو مفيش قيمة خاصة."""
    default = get_inpatient_setting('service_percent')
    if not company_id:
        return default
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT service_percent FROM company_service_percent WHERE company_id = %s', (company_id,))
    result = cur.fetchone()
    cur.close(); conn.close()
    return float(result[0]) if result else float(default)


def update_company_service_percent(company_id, value):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('''INSERT INTO company_service_percent (company_id, service_percent) VALUES (%s, %s)
                       ON CONFLICT (company_id) DO UPDATE SET service_percent = EXCLUDED.service_percent''',
                    (company_id, value))
        conn.commit(); st.cache_data.clear()
        return True, "✅ تم حفظ نسبة الخدمة للشركة"
    except Exception as e:
        conn.rollback(); return False, f"❌ {e}"
    finally:
        cur.close(); conn.close()


@st.cache_data(ttl=60)
def get_priced_services(company_id, category_ids=None, keywords=None):
    """خدمات مسعّرة للشركة، مع فلترة اختيارية بالملاحق وبكلمات في الاسم."""
    conn = get_db_connection(); cur = conn.cursor()
    sql = """SELECT s.id, s.name, bp.price, s.category_id FROM services s
             JOIN base_prices bp ON bp.service_id = s.id WHERE bp.company_id = %s"""
    params = [company_id]
    if category_ids:
        sql += " AND s.category_id IN (" + ",".join(["%s"] * len(category_ids)) + ")"
        params += list(category_ids)
    cur.execute(sql, params)
    rows = cur.fetchall()
    cur.close(); conn.close()
    result = [(r[0], r[1], float(r[2]), int(r[3]) if r[3] is not None else None) for r in rows]
    if keywords:
        result = [r for r in result if any(k in normalize_service_name(r[1]) for k in keywords)]
    return result


@st.cache_data(ttl=60)
def get_care_services_for_company(company_id):
    """خدمات العناية المسعّرة للشركة (ملاحق الرعاية والطوارئ)."""
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('''SELECT s.id, s.name, bp.price FROM services s
                   JOIN base_prices bp ON bp.service_id = s.id
                   WHERE bp.company_id = %s AND s.category_id IN (2, 3)
                   ORDER BY s.name''', (company_id,))
    rows = cur.fetchall()
    cur.close(); conn.close()
    return [(r[0], r[1], float(r[2])) for r in rows if 'رسوم' not in normalize_service_name(r[1])]


@st.cache_data(ttl=60)
def get_inpatient_review(company_id):
    """بيانات العناية المركزة/المتوسطة: الافتراضي + سعر الشركة إن موجود."""
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('''SELECT id, room_type, room_price, medical_supervision, nursing_care, companion_price
                   FROM inpatient_services WHERE id IN (6, 7) ORDER BY id''')
    defaults = cur.fetchall()
    override = {}
    if company_id:
        cur.execute('''SELECT inpatient_id, room_price, medical_supervision, nursing_care
                       FROM company_inpatient_prices WHERE company_id = %s AND inpatient_id IN (6, 7)''', (company_id,))
        override = {r[0]: tuple(r[1:]) for r in cur.fetchall()}
    cur.close(); conn.close()
    return [(d, override.get(d[0])) for d in defaults]


# القيم المرجعية من لائحة 2026 (سعر الإقامة، الإشراف الطبي، التمريض المركّز)
INPATIENT_REFERENCE = {
    6: (6000.0, 850.0, 700.0),   # العناية المركزة
    7: (4000.0, 650.0, 600.0),   # العناية المتوسطة
}


# ==================== دوال التحديث والحفظ ====================
def update_company_inpatient_price(company_id, inpatient_id, room_price, medical_supervision, nursing_care):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('INSERT INTO company_inpatient_prices (company_id, inpatient_id, room_price, medical_supervision, nursing_care) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (company_id, inpatient_id) DO UPDATE SET room_price = EXCLUDED.room_price, medical_supervision = EXCLUDED.medical_supervision, nursing_care = EXCLUDED.nursing_care', (company_id, inpatient_id, room_price, medical_supervision, nursing_care))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم تحديث أسعار الإقامة"
    except Exception as e: conn.rollback(); return False, f"❌ {e}"
    finally: cur.close(); conn.close()

def update_company_surgery_category_price(company_id, category_id, surgeon_fee, room_fee):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('INSERT INTO company_surgery_category_prices (company_id, category_id, surgeon_fee, room_fee) VALUES (%s, %s, %s, %s) ON CONFLICT (company_id, category_id) DO UPDATE SET surgeon_fee = EXCLUDED.surgeon_fee, room_fee = EXCLUDED.room_fee', (company_id, category_id, surgeon_fee, room_fee))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم تحديث أسعار التصنيف"
    except Exception as e: conn.rollback(); return False, f"❌ {e}"
    finally: cur.close(); conn.close()

def update_inpatient_setting(key, value):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('INSERT INTO inpatient_settings (setting_key, setting_value) VALUES (%s, %s) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value', (key, value))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم تحديث الإعداد"
    except Exception as e: conn.rollback(); return False, f"❌ {e}"
    finally: cur.close(); conn.close()

def update_company_c_arm_price(company_id, item_name, price):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('INSERT INTO company_c_arm_prices (company_id, item_name, price) VALUES (%s, %s, %s) ON CONFLICT (company_id, item_name) DO UPDATE SET price = EXCLUDED.price', (company_id, item_name, price))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم تحديث السعر"
    except Exception as e: conn.rollback(); return False, f"❌ {e}"
    finally: cur.close(); conn.close()

def update_consultation_price(company_id, price):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('INSERT INTO consultation_prices (company_id, price) VALUES (%s, %s) ON CONFLICT (company_id) DO UPDATE SET price = EXCLUDED.price', (company_id, price))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم تحديث سعر التشاور"
    except Exception as e: conn.rollback(); return False, f"❌ {e}"
    finally: cur.close(); conn.close()

def update_company_item_discount(company_id, item_key, discount_percent):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('INSERT INTO company_item_discounts (company_id, item_key, discount_percent) VALUES (%s, %s, %s) ON CONFLICT (company_id, item_key) DO UPDATE SET discount_percent = EXCLUDED.discount_percent', (company_id, item_key, discount_percent))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم تحديث الخصم"
    except Exception as e: conn.rollback(); return False, f"❌ {e}"
    finally: cur.close(); conn.close()

def add_company(name, contract_notes):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('INSERT INTO companies (name, contract_notes) VALUES (%s, %s)', (name, contract_notes))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم إضافة الشركة بنجاح!"
    except psycopg2.IntegrityError:
        conn.rollback(); cur.execute('UPDATE companies SET contract_notes = %s WHERE name = %s', (contract_notes, name))
        conn.commit(); st.cache_data.clear(); return True, "🔄 تم تحديث بيانات الشركة الموجودة!"
    finally: cur.close(); conn.close()

def add_service(category_id, service_name):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('INSERT INTO services (category_id, name) VALUES (%s, %s)', (category_id, service_name))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم إضافة الخدمة بنجاح!"
    except psycopg2.IntegrityError:
        conn.rollback(); return False, "⚠️ هذه الخدمة موجودة بالفعل في هذا التصنيف!"
    finally: cur.close(); conn.close()

def delete_service(service_id):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('SELECT c.name, bp.price FROM base_prices bp JOIN companies c ON c.id = bp.company_id WHERE bp.service_id = %s ORDER BY c.name', (service_id,))
        companies_with_price = cur.fetchall()
        if companies_with_price: cur.close(); conn.close(); return False, companies_with_price
        cur.execute('DELETE FROM services WHERE id = %s', (service_id,))
        conn.commit(); st.cache_data.clear(); return True, "✅ تم حذف الخدمة بنجاح!"
    except Exception as e: conn.rollback(); return False, f"❌ خطأ: {e}"
    finally: cur.close(); conn.close()

def update_service_category(service_id, new_category_id):
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute('UPDATE services SET category_id = %s WHERE id = %s', (new_category_id, service_id))
        if cur.rowcount == 0:
            conn.rollback(); return False, "❌ الخدمة غير موجودة في النظام"
        conn.commit(); st.cache_data.clear(); return True, "✅ تم تعديل ملحق الخدمة بنجاح!"
    except psycopg2.IntegrityError:
        conn.rollback(); return False, "⚠️ يوجد خدمة أخرى بنفس الاسم في الملحق الجديد!"
    except Exception as e:
        conn.rollback(); return False, f"❌ خطأ: {e}"
    finally: cur.close(); conn.close()

def add_discount(company_id, category_id, discount_percent):
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('INSERT INTO discounts (company_id, category_id, discount_percent) VALUES (%s, %s, %s) ON CONFLICT (company_id, category_id) DO UPDATE SET discount_percent = EXCLUDED.discount_percent', (company_id, category_id, discount_percent))
    conn.commit(); st.cache_data.clear(); cur.close(); conn.close()
    return True, "✅ تم حفظ الخصم بنجاح!"

@st.cache_data(ttl=120, show_spinner=False)
def search_price(company_name, service_name):
    """استعلام واحد بدل اتنين + كاش للبحث المتكرر — أسرع في عرض النتيجة."""
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('''
        SELECT bp.price, COALESCE(d.discount_percent, 0)
        FROM base_prices bp
        JOIN companies c ON c.id = bp.company_id
        JOIN services s ON s.id = bp.service_id
        LEFT JOIN discounts d ON d.company_id = bp.company_id AND d.category_id = s.category_id
        WHERE c.name = %s AND s.name = %s
    ''', (company_name, service_name))
    result = cur.fetchone()
    cur.close(); conn.close()
    if not result:
        return None, "❌ الخدمة غير موجودة لهذه الشركة"
    base_price, discount_percent = float(result[0]), float(result[1])
    final_price = base_price * (1 - discount_percent / 100)
    return {'base_price': base_price, 'discount_percent': discount_percent, 'final_price': round(final_price, 2)}, None

def calculate_patient_share(base_price, patient_percent, discount_percent):
    patient_share = base_price * (patient_percent / 100)
    company_share_before_discount = base_price - patient_share
    company_discount = company_share_before_discount * (discount_percent / 100)
    company_final = company_share_before_discount - company_discount
    return {
        'patient_share': patient_share, 
        'company_discount': company_discount,
        'company_final': company_final, 
        'base_price': base_price, 
        'discount_percent': discount_percent
    }

def normalize_service_name(name):
    if pd.isna(name): return ""
    name = str(name).lower(); name = re.sub(r'\([^)]*\)', '', name); name = re.sub(r'[^\w\s]', '', name)
    return ' '.join(name.split()).strip()

def find_similar_service(service_name, existing_services, threshold=0.85):
    if not existing_services: return None
    normalized = normalize_service_name(service_name); best_match, best_score = None, 0
    for existing in existing_services:
        score = SequenceMatcher(None, normalized, normalize_service_name(existing)).ratio()
        if score > best_score: best_score = score; best_match = existing
    return best_match if best_score >= threshold else None

def upload_price_list_from_excel(df, company_id):
    conn = get_db_connection(); cur = conn.cursor()
    cur.execute('SELECT name FROM services'); existing_services = [r[0] for r in cur.fetchall()]
    if not existing_services: cur.close(); conn.close(); return [], [], ["❌ لا توجد خدمات مسجلة في النظام."]
    service_col, price_col = None, None
    for col in df.columns:
        col_lower = str(col).lower()
        if any(k in col_lower for k in ['خدمة', 'اسم', 'service', 'البند', 'البيان']): service_col = col
        if any(k in col_lower for k in ['سعر', 'price', 'قيمة', 'تكلفة']): price_col = col
    if not service_col or not price_col: cur.close(); conn.close(); return [], [], ["❌ لم يتم العثور على أعمدة الخدمة والسعر."]
    uploaded, not_found, errors = [], [], []
    for _, row in df.iterrows():
        s_name = str(row[service_col]).strip(); p_val = row[price_col]
        if pd.isna(s_name) or s_name in ['', 'nan']: continue
        try: price = float(p_val); 
        except: continue
        if price <= 0: continue
        matched = find_similar_service(s_name, existing_services)
        if matched:
            cur.execute('SELECT id FROM services WHERE name = %s', (matched,)); s_res = cur.fetchone()
            if s_res:
                try:
                    cur.execute('INSERT INTO base_prices (company_id, service_id, price) VALUES (%s, %s, %s) ON CONFLICT (company_id, service_id) DO UPDATE SET price = EXCLUDED.price', (company_id, s_res[0], price))
                    uploaded.append({'service': s_name, 'matched_to': matched, 'price': price})
                except Exception as e: errors.append(f"خطأ في رفع '{s_name}': {e}")
        else: not_found.append(s_name)
    conn.commit(); st.cache_data.clear(); cur.close(); conn.close()
    return uploaded, not_found, errors

# ==================== المصادقة ====================
ADMIN_PASSWORD = "admin123"
def check_password(password): return password == ADMIN_PASSWORD


# ==================== واجهة التطبيق ====================
st.set_page_config(page_title="نظام إدارة أسعار العقود الطبية", page_icon="🏥", layout="wide")

# عرض رسائل النجاح أو الخطأ
display_flash()

ensure_tables_exist()

if 'is_admin' not in st.session_state: st.session_state.is_admin = False
if 'show_login' not in st.session_state: st.session_state.show_login = False

st.title("🏥 نظام إدارة أسعار العقود الطبية")
st.markdown("---")

# ==================== القائمة الجانبية ====================
st.sidebar.title("🏥 القائمة")
public_menu = st.sidebar.radio("📋 اختر العملية", ["🔍 البحث عن سعر", "🧾 فاتورة موحدة (داخلي/عناية/عملية)"])
st.sidebar.markdown("---")

if st.sidebar.button("⚙️ إدارة المحتوى"):
    st.session_state.show_login = True

if st.session_state.get('show_login', False):
    with st.sidebar:
        with st.form(key="admin_form"):
            password = st.text_input("🔑 أدخل كلمة المرور", type="password")
            col1, col2 = st.columns(2)
            with col1: submit = st.form_submit_button("تسجيل الدخول")
            with col2: cancel = st.form_submit_button("إلغاء")
            if submit:
                if check_password(password):
                    st.session_state.is_admin = True; st.session_state.show_login = False; st.rerun()
                else: st.error("❌ كلمة المرور غير صحيحة")
            if cancel: st.session_state.show_login = False; st.rerun()

if st.session_state.is_admin:
    st.sidebar.markdown("---"); st.sidebar.success("✅ وضع المدير")
    admin_menu = st.sidebar.radio("⚙️ إدارة النظام", [
        "🏢 إدارة الشركات", "🧪 إدارة الخدمات", "🏷️ إدارة الخصومات", "⚙️ إعدادات القسم الداخلي", "📊 عرض البيانات", "📤 رفع لائحة أسعار", "✏️ تعديل الأسعار الفردية"
    ])
    current_page = admin_menu
    st.sidebar.markdown("---")
    if st.sidebar.button("🚪 تسجيل الخروج", use_container_width=True):
        st.session_state.is_admin = False; st.session_state.show_login = False; st.rerun()
else:
    current_page = public_menu


# ==================== صفحة البحث عن سعر (فاتورة متعددة) ====================
if current_page == "🔍 البحث عن سعر":
    
    st.markdown("""
    <style>
    .receipt-container {
        background-color: #ffffff;
        border-radius: 12px;
        padding: 30px;
        box-shadow: 0 10px 30px rgba(0,0,0,0.08);
        max-width: 900px;
        margin: 0 auto;
        direction: rtl;
        font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
        position: relative;
    }
    .receipt-container::after {
        content: '';
        position: absolute;
        bottom: -10px;
        left: 0;
        right: 0;
        height: 20px;
        background-size: 20px 20px;
        background-image: radial-gradient(circle at 10px 0, transparent 10px, #ffffff 11px);
    }
    .receipt-header {
        text-align: center;
        border-bottom: 2px dashed #E2E8F0;
        padding-bottom: 15px;
        margin-bottom: 20px;
    }
    .receipt-header h2 { margin: 0; color: #1E293B; font-weight: 800; }
    
    .receipt-table {
        width: 100%;
        border-collapse: collapse;
        margin-bottom: 20px;
        font-size: 14px;
    }
    .receipt-table th {
        text-align: right;
        color: #64748B;
        font-weight: bold;
        padding: 10px;
        border-bottom: 1px solid #E2E8F0;
    }
    .receipt-table td {
        padding: 12px 10px;
        border-bottom: 1px dashed #E2E8F0;
        color: #334155;
        text-align: right; 
    }
    .receipt-row {
        display: flex;
        justify-content: space-between;
        direction: rtl;
        margin-bottom: 12px;
        color: #334155;
        font-size: 16px;
        font-weight: 600;
    }
    .receipt-row.total {
        border-top: 2px dashed #E2E8F0;
        padding-top: 15px;
        margin-top: 15px;
        font-size: 20px;
        font-weight: 900;
        color: #0F172A;
    }
    .receipt-row.final {
        font-size: 28px;
        font-weight: 900;
        color: #2563EB;
        border-bottom: 2px dashed #E2E8F0;
        padding-bottom: 15px;
        margin-bottom: 20px;
    }
    </style>
    """, unsafe_allow_html=True)

    st.header("🔍 البحث عن سعر وإصدار فاتورة")

    if 'invoice_cart' not in st.session_state:
        st.session_state.invoice_cart = []

    companies_df = get_all_companies()
    services_df = get_all_services()

    if companies_df.empty or services_df.empty:
        st.warning("⚠️ تأكد من وجود شركات وخدمات مسجلة في النظام.")
    else:
        with st.container(border=True):
            col1, col2, col3, col4 = st.columns([2, 2, 1, 1])
            with col1:
                company_name = st.selectbox("🏢 الشركة", companies_df['name'].tolist())
            with col2:
                service_name = st.selectbox("🔍 الخدمة", services_df['name'].tolist())
            with col3:
                quantity = st.number_input("🔢 الكمية", min_value=0.1, value=1.0, step=0.5, format="%.2f")
            with col4:
                patient_percent = st.number_input("🧑‍⚕️ نسبة المريض (%)", min_value=0.0, max_value=100.0, value=0.0, step=0.5)

            st.markdown("<br>", unsafe_allow_html=True)
            
            if st.button("➕ إضافة الخدمة للفاتورة", type="primary", use_container_width=True):
                result, error = search_price(company_name, service_name)
                if error:
                    st.error(error)
                else:
                    total_base = result['base_price'] * quantity
                    calculation = calculate_patient_share(total_base, patient_percent, result['discount_percent'])
                    
                    st.session_state.invoice_cart.append({
                        'company': company_name,
                        'service': service_name,
                        'qty': quantity,
                        'patient_pct': patient_percent,
                        'base_price': result['base_price'],
                        'discount': result['discount_percent'],
                        'discount_amount': calculation['company_discount'],
                        'total_base': total_base,
                        'patient_share': calculation['patient_share'],
                        'company_share': calculation['company_final']
                    })
                    st.success("✅ تم إضافة الخدمة للفاتورة")

        if st.session_state.invoice_cart:
            st.markdown("---")
            st.subheader("🛒 الخدمات المضافة")
            
            for i, item in enumerate(st.session_state.invoice_cart):
                col1, col2, col3, col4, col5, col6 = st.columns([3, 1, 1, 1, 1, 0.5])
                with col1: st.write(f"**{item['service']}** ({item['company']})")
                with col2: st.write(f"كمية: {item['qty']}")
                with col3: st.write(f"أساسي: {item['total_base']:,.2f}")
                with col4: st.write(f"خصم: {item['discount']}%")
                with col5: st.write(f"مريض: {item['patient_share']:,.2f}")
                with col6:
                    if st.button("🗑️", key=f"del_{i}"):
                        st.session_state.invoice_cart.pop(i)
                        st.rerun()
            
            if st.button("🧹 مسح الفاتورة بالكامل", type="secondary"):
                st.session_state.invoice_cart = []
                st.rerun()

            st.markdown("<br><br>", unsafe_allow_html=True)
            
            table_rows = ""
            grand_total_base = 0
            grand_total_discount = 0
            grand_total_patient = 0
            grand_total_company = 0

            for item in st.session_state.invoice_cart:
                table_rows += f"<tr><td>{item['service']}</td><td>{item['qty']}</td><td>{item['base_price']:,.2f}</td><td>{item['discount']}%</td><td style='color:#EF4444;'>{item.get('discount_amount', 0.0):,.2f}</td><td>{item['patient_share']:,.2f}</td><td>{item['company_share']:,.2f}</td></tr>"
                
                grand_total_base += item['total_base']
                grand_total_discount += item.get('discount_amount', 0.0)
                grand_total_patient += item['patient_share']
                grand_total_company += item['company_share']

            grand_total_final = grand_total_patient + grand_total_company

            receipt_html = f"""<div class="receipt-container">
<div class="receipt-header">
<h2>فاتورة تسعير خدمات</h2>
<p>شركة: {st.session_state.invoice_cart[0]['company']}</p>
</div>
<table class="receipt-table">
<thead>
<tr>
<th>الخدمة</th>
<th>الكمية</th>
<th>سعر الوحدة</th>
<th>الخصم</th>
<th>مبلغ الخصم</th>
<th>تحمل المريض</th>
<th>تحمل الشركة</th>
</tr>
</thead>
<tbody>
{table_rows}
</tbody>
</table>
<div class="receipt-row total">
<span>الإجمالي الأساسي:</span>
<span>{grand_total_base:,.2f} ج.م</span>
</div>
<div class="receipt-row" style="color: #EF4444;">
<span>إجمالي مبلغ الخصم:</span>
<span>{grand_total_discount:,.2f} ج.م</span>
</div>
<div class="receipt-row">
<span>إجمالي تحمل المريض:</span>
<span>{grand_total_patient:,.2f} ج.م</span>
</div>
<div class="receipt-row">
<span>إجمالي تحمل الشركة:</span>
<span>{grand_total_company:,.2f} ج.م</span>
</div>
<div class="receipt-row final">
<span>المطلوب دفعه:</span>
<span>{grand_total_final:,.2f} ج.م</span>
</div>
</div>"""
            
            st.markdown(receipt_html, unsafe_allow_html=True)


# ==================== صفحة القسم الداخلي ====================
elif current_page == "🏥 القسم الداخلي":
    st.header("🏥 القسم الداخلي - فاتورة متكاملة")
    st.subheader("📝 بيانات الفاتورة")

    col1, col2, col3 = st.columns(3)
    with col1:
        companies_df = get_all_companies()
        company_list = ["اختر الشركة"] + companies_df['name'].tolist()
        selected_company = st.selectbox("🏢 الشركة", company_list)
        company_id = int(companies_df[companies_df['name'] == selected_company]['id'].values[0]) if selected_company != "اختر الشركة" else None

    with col2:
        surgery_services = get_all_surgery_services()
        surgery_list = ["لا توجد عملية"]
        surgery_dict = {}
        for row in surgery_services:
            display_name = f"{row[1]} ({row[2]})"
            surgery_list.append(display_name); surgery_dict[display_name] = row
        selected_surgery = st.selectbox("🔪 العملية الجراحية", surgery_list)
        surgery_data = surgery_dict.get(selected_surgery) if selected_surgery != "لا توجد عملية" else None

    with col3:
        inpatient_services = get_inpatient_services()
        inpatient_list = ["لا توجد إقامة"]
        inpatient_dict = {}
        for row in inpatient_services:
            room_type = str(row[1])
            inpatient_list.append(room_type); inpatient_dict[room_type] = row
        selected_inpatient = st.selectbox("🛏️ نوع الإقامة", inpatient_list)
        inpatient_data = inpatient_dict.get(selected_inpatient) if selected_inpatient != "لا توجد إقامة" else None

    inpatient_days = 1.0
    if inpatient_data:
        col1, col2 = st.columns([1, 3])
        with col1: inpatient_days = st.number_input("📅 عدد الأيام", min_value=0.5, value=1.0, step=0.5, format="%.1f")
        with col2: st.info(f"💡 الإقامة: **{inpatient_days}** يوم")

    col1, col2, col3 = st.columns(3)
    with col1: supplies_value = st.number_input("📦 قيمة المستلزمات", min_value=0.0, value=0.0, step=1.0, format="%.2f")
    with col2: meds_value = st.number_input("💊 قيمة الأدوية", min_value=0.0, value=0.0, step=1.0, format="%.2f")
    with col3: labs_value = st.number_input("🧪 قيمة التحاليل", min_value=0.0, value=0.0, step=1.0, format="%.2f")

    st.markdown("**🔧 خدمات إضافية:**")
    col1, col2, col3 = st.columns(3)
    with col1: has_plates = st.checkbox("🔩 شرائح ومسامير")
    with col2: has_scope = st.checkbox("🔬 منظار")
    with col3: has_c_arm = st.checkbox("🩻 جهاز السي آرم")

    plates_value, scope_value, c_arm_device_count, c_arm_images_count, c_arm_tech_count = 0.0, 0.0, 0, 0, 0
    if has_plates: plates_value = st.number_input("💰 قيمة الشرائح والمسامير", min_value=0.0, value=0.0, step=1.0, format="%.2f")
    if has_scope: scope_value = st.number_input("💰 قيمة المنظار", min_value=0.0, value=0.0, step=1.0, format="%.2f")
    if has_c_arm:
        st.markdown("**🩻 جهاز السي آرم (أدخل العدد):**")
        col1, col2, col3 = st.columns(3)
        with col1: c_arm_device_count = st.number_input("عدد الجهاز", min_value=0, value=0, step=1)
        with col2: c_arm_images_count = st.number_input("عدد الصور", min_value=0, value=0, step=1)
        with col3: c_arm_tech_count = st.number_input("عدد الفني", min_value=0, value=0, step=1)

    # التعديل الجديد: فلاتر التخدير والمساعد
    has_anesthesia = True
    has_assistant = True
    if surgery_data:
        col_chk1, col_chk2 = st.columns(2)
        with col_chk1:
            has_anesthesia = st.checkbox("💉 تفعيل التخدير والتشاور", value=True)
        with col_chk2:
            has_assistant = st.checkbox("🩺 تفعيل مساعد الجراح", value=True)

    st.markdown("---"); st.markdown("**➕ بنود إضافية:**")
    if 'additional_items' not in st.session_state: st.session_state.additional_items = []
    if st.button("➕ إضافة بند إضافي", key="add_additional_item"):
        st.session_state.additional_items.append({'id': str(uuid.uuid4()), 'name': '', 'price': 0.0}); st.rerun()

    if st.session_state.additional_items:
        for idx, item in enumerate(st.session_state.additional_items):
            item_id = item['id']
            col1, col2, col3 = st.columns([3, 2, 1])
            with col1: item['name'] = st.text_input("اسم البند", value=item['name'], key=f"add_name_{item_id}", placeholder="اسم البند", label_visibility="collapsed")
            with col2: item['price'] = st.number_input("السعر", min_value=0.0, value=float(item['price']), step=1.0, format="%.2f", key=f"add_price_{item_id}", label_visibility="collapsed")
            with col3:
                if st.button("🗑️", key=f"remove_{item_id}"): st.session_state.additional_items.pop(idx); st.rerun()

    st.markdown("---"); st.subheader("📋 الفاتورة")

    service_percent = get_company_service_percent(company_id)
    stamp_fee = get_inpatient_setting('stamp_fee')
    profit_margin_percent = get_inpatient_setting('profit_margin_percent')
    anesthesia_percent = get_inpatient_setting('anesthesia_percent')
    assistant_percent = get_inpatient_setting('assistant_percent')
    company_discounts = get_all_company_discounts(company_id)

    invoice = []

    if inpatient_data:
        inpatient_id = inpatient_data[0]
        if company_id:
            prices = get_company_inpatient_price(company_id, inpatient_id)
            room_price, medical_supervision, nursing_care = prices[0], prices[1], prices[2]
        else:
            room_price, medical_supervision, nursing_care = inpatient_data[2], inpatient_data[3], inpatient_data[4]

        total_room, total_supervision, total_nursing = room_price * inpatient_days, medical_supervision * inpatient_days, nursing_care * inpatient_days
        if company_id:
            total_room *= (1 - company_discounts.get('room_stay', 0) / 100)
            total_supervision *= (1 - company_discounts.get('supervision', 0) / 100)
            total_nursing *= (1 - company_discounts.get('nursing', 0) / 100)

        if inpatient_days == 1: invoice.extend([(f"الإقامة ({inpatient_data[1]})", total_room), ("اشراف طبي", total_supervision), ("تمريض مركز", total_nursing)])
        else: invoice.extend([(f"الإقامة ({inpatient_data[1]}) × {inpatient_days} يوم", total_room), (f"اشراف طبي × {inpatient_days} يوم", total_supervision), (f"تمريض مركز × {inpatient_days} يوم", total_nursing)])

    surgeon_fee, anesthesia_fee, assistant_fee, room_fee = 0, 0, 0, 0
    if surgery_data:
        service_id = surgery_data[0]
        conn = get_db_connection(); cur = conn.cursor()
        cur.execute('SELECT surgery_category_id FROM services WHERE id = %s', (service_id,)); cat_result = cur.fetchone()
        cur.close(); conn.close()

        if cat_result and company_id:
            prices = get_company_surgery_category_price(company_id, cat_result[0])
            surgeon_fee, room_fee = prices[0], prices[1]
        else: surgeon_fee, room_fee = surgery_data[3], surgery_data[4]

        # التعديل الجديد: حساب التخدير والمساعد بناءً على الفلاج
        anesthesia_fee = surgeon_fee * (anesthesia_percent / 100) if has_anesthesia else 0
        assistant_fee = surgeon_fee * (assistant_percent / 100) if has_assistant else 0
        
        if company_id:
            surgeon_fee *= (1 - company_discounts.get('surgeon', 0) / 100)
            room_fee *= (1 - company_discounts.get('room_operation', 0) / 100)
            anesthesia_fee *= (1 - company_discounts.get('anesthesia', 0) / 100)
            assistant_fee *= (1 - company_discounts.get('assistant', 0) / 100)

        invoice.append(("اتعاب جراح", surgeon_fee))
        if has_anesthesia: invoice.append(("أجور تخدير", anesthesia_fee))
        if has_assistant: invoice.append(("أجر مساعد جراح", assistant_fee))
        invoice.append(("فتح غرفة عمليات", room_fee))

    if company_id and has_anesthesia and surgery_data:
        consultation = get_consultation_price(company_id)
        if consultation > 0: consultation *= (1 - company_discounts.get('consultation', 0) / 100); invoice.append(("التشاور", consultation))

    if labs_value > 0:
        if company_id: labs_value *= (1 - company_discounts.get('labs', 0) / 100)
        invoice.append(("التحاليل", labs_value))

    if has_plates and plates_value > 0:
        if company_id: plates_value *= (1 - company_discounts.get('plates', 0) / 100)
        invoice.append(("شرائح ومسامير", plates_value))
        invoice.append((f"هامش ربح {int(profit_margin_percent)}%", plates_value * (profit_margin_percent / 100)))

    if has_scope and scope_value > 0:
        if company_id: scope_value *= (1 - company_discounts.get('scope', 0) / 100)
        invoice.append(("المنظار", scope_value))

    if has_c_arm and company_id:
        c_arm_dict = {name: price for name, price in get_company_c_arm_prices(company_id)}
        c_arm_discount = 1 - (company_discounts.get('c_arm', 0) / 100)
        if c_arm_device_count > 0: invoice.append(("جهاز السي آرم", c_arm_device_count * c_arm_dict.get('جهاز السي آرم', 0) * c_arm_discount))
        if c_arm_images_count > 0: invoice.append(("صور السي آرم", c_arm_images_count * c_arm_dict.get('صور السي آرم', 0) * c_arm_discount))
        if c_arm_tech_count > 0: invoice.append(("فني السي آرم", c_arm_tech_count * c_arm_dict.get('فني السي آرم', 0) * c_arm_discount))

    if supplies_value > 0:
        if company_id: supplies_value *= (1 - company_discounts.get('supplies', 0) / 100)
        invoice.append(("المستلزمات", supplies_value))

    for item in st.session_state.get('additional_items', []):
        if item['name'] and item['price'] > 0: invoice.append((item['name'], item['price']))

    service_fee = sum(v for _, v in invoice) * (service_percent / 100)
    invoice.append(("الخدمة", service_fee))

    if meds_value > 0:
        if company_id: meds_value *= (1 - company_discounts.get('meds', 0) / 100)
        invoice.append(("الادوية", meds_value))

    invoice.append(("الدمغة", stamp_fee))

    invoice_rows, total = [], 0
    for item, value in invoice:
        invoice_rows.append((item, value))
        total += value

    invoice_data = [{"البيان": item, "اجمالي المبلغ": f"{value:,.2f}"} for item, value in invoice_rows]
    invoice_data.append({"البيان": "الاجمالي", "اجمالي المبلغ": f"{total:,.2f}"})

    st.dataframe(pd.DataFrame(invoice_data), hide_index=True, use_container_width=True, height=(len(invoice_data) * 35) + 38)

    excel_data = build_invoice_excel(invoice_rows, total)
    file_stamp = datetime.now().strftime("%Y-%m-%dT%H-%M")
    st.download_button(
        "📥 تحميل Excel منسق",
        data=excel_data,
        file_name=f"{file_stamp}_export.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
        key="download_inpatient_invoice_excel",
    )
    st.success(f"💎 **الإجمالي: {total:,.2f} ج.م**")


# ==================== فاتورة العنايات (بنفس طريقة القسم الداخلي) ====================
elif current_page == "🧾 فاتورة موحدة (داخلي/عناية/عملية)":
    st.header("🧾 فاتورة موحدة (داخلي / عناية / عملية)")
    st.caption("فاتورة واحدة تجمع الإقامة/العناية + العملية (اختياري) + الخدمات.")

    companies_df = get_all_companies()
    if companies_df.empty:
        st.warning("⚠️ لا توجد شركات مسجلة.")
    else:
        # تطبيق تحميل معلق قبل إنشاء الودجتس (لتجنب خطأ تعديل session_state بعد إنشاء الودجت)
        pending = st.session_state.pop('_careinv_pending_load', None)
        if pending:
            p = pending.get('payload', {})
            st.session_state['careinv_draft_name'] = pending.get('name', '')
            if pending.get('company_name') and pending['company_name'] in companies_df['name'].tolist():
                st.session_state['careinv_company'] = pending['company_name']
            st.session_state['care_stays'] = p.get('care_stays', [])
            st.session_state['care_service_cart'] = p.get('care_service_cart', [])
            st.session_state['careinv_supplies'] = float(p.get('supplies', 0) or 0)
            st.session_state['careinv_meds'] = float(p.get('meds', 0) or 0)
            st.session_state['careinv_labs_manual'] = float(p.get('labs_manual', 0) or 0)
            st.session_state['careinv_plates_val'] = float(p.get('plates_value', 0) or 0)
            st.session_state['careinv_scope_val'] = float(p.get('scope_value', 0) or 0)
            st.session_state['careinv_extra_items'] = p.get('extra_items', [])
            st.session_state['careinv_surgeries'] = p.get('surgeries', [])

        # ===== حفظ / تحميل مسودة الفاتورة =====
        drafts = list_care_invoice_drafts()
        draft_names = [d[0] for d in drafts]
        d1, d2, d3, d4 = st.columns([2, 2, 1, 1])
        with d1:
            draft_name = st.text_input("📝 اسم الفاتورة (للحفظ)", key="careinv_draft_name", placeholder="مثال: مريض 123")
        with d2:
            load_name = st.selectbox("📂 تحميل فاتورة محفوظة", ["— اختر —"] + draft_names, key="careinv_load_name")
        with d3:
            save_clicked = st.button("💾 حفظ", key="careinv_save_draft", use_container_width=True)
        with d4:
            load_clicked = st.button("📥 تحميل", key="careinv_load_draft", use_container_width=True)

        if load_clicked and load_name and load_name != "— اختر —":
            loaded = load_care_invoice_draft(load_name)
            if loaded:
                st.session_state['_careinv_pending_load'] = {
                    'name': load_name,
                    'company_name': loaded.get('company_name'),
                    'payload': loaded.get('payload', {}),
                }
                flash_success(f"✅ تم تحميل الفاتورة: {load_name}")
                st.rerun()
            else:
                flash_error("❌ لم يتم العثور على الفاتورة")

        if save_clicked:
            if not draft_name or not draft_name.strip():
                flash_error("❌ اكتب اسم للفاتورة الأول")
                st.rerun()
            else:
                payload = {
                    'care_stays': st.session_state.get('care_stays', []),
                    'care_service_cart': st.session_state.get('care_service_cart', []),
                    'supplies': float(st.session_state.get('careinv_supplies', 0) or 0),
                    'meds': float(st.session_state.get('careinv_meds', 0) or 0),
                    'labs_manual': float(st.session_state.get('careinv_labs_manual', 0) or 0),
                    'plates_value': float(st.session_state.get('careinv_plates_val', 0) or 0),
                    'scope_value': float(st.session_state.get('careinv_scope_val', 0) or 0),
                    'extra_items': st.session_state.get('careinv_extra_items', []),
                    'surgeries': st.session_state.get('careinv_surgeries', []),
                }
                company_for_save = st.session_state.get('careinv_company', companies_df['name'].tolist()[0])
                ok, msg = save_care_invoice_draft(draft_name.strip(), company_for_save, payload)
                if ok:
                    flash_success(msg)
                else:
                    flash_error(msg)
                st.rerun()

        # حذف المسودة (اختياري)
        if draft_names:
            with st.expander("🗑️ حذف فاتورة محفوظة"):
                del_name = st.selectbox("اختر الفاتورة", draft_names, key="careinv_del_name")
                if st.button("حذف", key="careinv_delete_draft"):
                    if delete_care_invoice_draft(del_name):
                        flash_success(f"✅ تم حذف: {del_name}")
                        st.rerun()
                    else:
                        flash_error("❌ فشل الحذف")

        st.markdown("---")

        company_name = st.selectbox("🏢 الجهة المتعاقدة", companies_df['name'].tolist(), key="careinv_company")
        company_id = int(companies_df[companies_df['name'] == company_name]['id'].values[0])

        st.markdown("**🛏️ فترات الإقامة / العناية (ممكن تضيف أكتر من فترة):**")
        if 'care_stays' not in st.session_state:
            st.session_state.care_stays = []
        all_inpatient = get_inpatient_services()
        stay_options = {str(r[1]): r for r in all_inpatient}
        c1, c2, c3 = st.columns([3, 1, 1])
        with c1:
            stay_type = st.selectbox("نوع الإقامة/العناية", list(stay_options.keys()), key="careinv_stay_type")
        with c2:
            stay_days = st.number_input("الأيام", min_value=0.5, value=1.0, step=0.5, format="%.1f", key="careinv_stay_days")
        with c3:
            st.write("")
            if st.button("➕ إضافة فترة", key="careinv_add_stay"):
                r = stay_options[stay_type]
                st.session_state.care_stays.append({'id': int(r[0]), 'name': str(r[1]), 'days': float(stay_days)})

        if st.session_state.care_stays:
            for i, stay in enumerate(st.session_state.care_stays):
                sc1, sc2, sc3 = st.columns([3, 1, 1])
                with sc1: st.write(f"**{stay['name']}** — {stay['days']:g} يوم")
                with sc2: st.write("")
                with sc3:
                    if st.button("🗑️", key=f"careinv_del_stay_{i}"):
                        st.session_state.care_stays.pop(i)
            if st.button("🧹 مسح الفترات", key="careinv_clear_stays"):
                st.session_state.care_stays = []
        else:
            st.caption("لم تُضف فترات بعد — اختر النوع والأيام واضغط «إضافة فترة».")

        st.markdown("---")
        st.markdown("**🔪 عمليات جراحية (اختياري - يدعم أكثر من عملية في نفس الجلسة):**")
        if 'careinv_surgeries' not in st.session_state:
            st.session_state.careinv_surgeries = []
        surgery_services = get_all_surgery_services()
        surgery_dict = {}
        surgery_list = []
        for row in surgery_services:
            display_name = f"{row[1]} ({row[2]})"
            surgery_list.append(display_name)
            surgery_dict[display_name] = row
        if surgery_list:
            sc1, sc2 = st.columns([4, 1])
            with sc1:
                selected_surgery = st.selectbox("العملية", surgery_list, key="careinv_surgery")
            with sc2:
                st.write("")
                if st.button("➕ إضافة عملية", key="careinv_add_surgery"):
                    row = surgery_dict[selected_surgery]
                    st.session_state.careinv_surgeries.append({
                        'service_id': int(row[0]),
                        'name': row[1],
                        'category': row[2],
                        'surgeon_fee': float(row[3]),
                        'room_fee': float(row[4]),
                    })
                    st.rerun()
        if st.session_state.careinv_surgeries:
            for i, s in enumerate(st.session_state.careinv_surgeries):
                sc1, sc2, sc3 = st.columns([4, 1, 1])
                with sc1:
                    st.write(f"**{s['name']}** ({s.get('category','')})")
                with sc2:
                    st.caption("الأكبر = 100%، والباقي 50%")
                with sc3:
                    if st.button("🗑️", key=f"careinv_del_surg_{i}"):
                        st.session_state.careinv_surgeries.pop(i)
                        st.rerun()
            if st.button("🧹 مسح العمليات", key="careinv_clear_surg"):
                st.session_state.careinv_surgeries = []
                st.rerun()
        else:
            st.caption("لا توجد عمليات مضافة.")

        has_anesthesia = True
        has_assistant = True
        if st.session_state.careinv_surgeries:
            ca1, ca2 = st.columns(2)
            with ca1:
                has_anesthesia = st.checkbox("💉 تفعيل التخدير والتشاور", value=True, key="careinv_anesthesia")
            with ca2:
                has_assistant = st.checkbox("🩺 تفعيل مساعد الجراح", value=True, key="careinv_assistant")

        st.markdown("**📦 مستلزمات وأدوية:**")
        c1, c2, c3 = st.columns(3)
        with c1: supplies = st.number_input("📦 مستلزمات طبية", min_value=0.0, value=0.0, step=10.0, key="careinv_supplies")
        with c2: meds = st.number_input("💊 الأدوية", min_value=0.0, value=0.0, step=10.0, key="careinv_meds")
        with c3: labs_manual = st.number_input("🧪 تحاليل (قيمة يدوية)", min_value=0.0, value=0.0, step=10.0, key="careinv_labs_manual")

        st.markdown("**🔧 خدمات إضافية (للعمليات):**")
        ex1, ex2, ex3 = st.columns(3)
        with ex1: has_plates = st.checkbox("🔩 شرائح ومسامير", key="careinv_has_plates")
        with ex2: has_scope = st.checkbox("🔬 منظار", key="careinv_has_scope")
        with ex3: has_c_arm = st.checkbox("🩻 جهاز السي آرم", key="careinv_has_carm")
        plates_value = scope_value = 0.0
        c_arm_device_count = c_arm_images_count = c_arm_tech_count = 0
        if has_plates:
            plates_value = st.number_input("💰 قيمة الشرائح والمسامير", min_value=0.0, value=0.0, step=1.0, format="%.2f", key="careinv_plates_val")
        if has_scope:
            scope_value = st.number_input("💰 قيمة المنظار", min_value=0.0, value=0.0, step=1.0, format="%.2f", key="careinv_scope_val")
        if has_c_arm:
            cc1, cc2, cc3 = st.columns(3)
            with cc1: c_arm_device_count = st.number_input("عدد الجهاز", min_value=0, value=0, step=1, key="careinv_carm_dev")
            with cc2: c_arm_images_count = st.number_input("عدد الصور", min_value=0, value=0, step=1, key="careinv_carm_img")
            with cc3: c_arm_tech_count = st.number_input("عدد الفني", min_value=0, value=0, step=1, key="careinv_carm_tech")

        st.markdown("**➕ بنود إضافية (اسم/سعر):**")
        if 'careinv_extra_items' not in st.session_state:
            st.session_state.careinv_extra_items = []
        if st.button("➕ إضافة بند إضافي", key="careinv_add_extra"):
            st.session_state.careinv_extra_items.append({'id': str(uuid.uuid4()), 'name': '', 'price': 0.0})
            st.rerun()
        for idx, item in enumerate(st.session_state.careinv_extra_items):
            item_id = item['id']
            ec1, ec2, ec3 = st.columns([3, 2, 1])
            with ec1:
                item['name'] = st.text_input("اسم البند", value=item.get('name',''), key=f"careinv_extra_name_{item_id}", label_visibility="collapsed")
            with ec2:
                item['price'] = st.number_input("السعر", min_value=0.0, value=float(item.get('price',0.0)), step=1.0, format="%.2f", key=f"careinv_extra_price_{item_id}", label_visibility="collapsed")
            with ec3:
                if st.button("🗑️", key=f"careinv_extra_del_{item_id}"):
                    st.session_state.careinv_extra_items.pop(idx)
                    st.rerun()

        def render_item_picker(title, key, options, cart_key, discount_fn=None, price_map=None):
            st.markdown(f"**{title}:**")
            if cart_key not in st.session_state:
                st.session_state[cart_key] = []
            if not options:
                st.caption("لا توجد خدمات مسعّرة.")
                return
            # اكتب داخل خانة البند نفسه والاختيارات بتتقل مع كل حرف
            labels = {f"{o[1]} — {o[2]:,.0f} ج.م": o for o in options}
            c1, c2, c3 = st.columns([3, 1, 1])
            with c1:
                chosen = st.selectbox("البند", list(labels), key=f"{key}_sel")
            with c2:
                qty = st.number_input("العدد", min_value=0.1, value=1.0, step=0.5, format="%.2f", key=f"{key}_qty")
            with c3:
                st.write("")
                if st.button("➕ إضافة", key=f"{key}_add"):
                    o = labels.get(chosen)
                    if o:
                        existing = next((x for x in st.session_state[cart_key] if x.get('id') == o[0]), None)
                        if existing:
                            existing['qty'] = float(existing.get('qty', 0)) + float(qty)
                            existing['price'] = o[2]
                            existing['cat'] = o[3] if len(o) > 3 else None
                        else:
                            st.session_state[cart_key].append({
                                'id': o[0], 'name': o[1], 'price': o[2], 'qty': float(qty),
                                'cat': o[3] if len(o) > 3 else None
                            })
                        st.rerun()
            if st.session_state[cart_key]:
                # دمج أي تكرارات موجودة (نفس الخدمة)
                merged = []
                seen = {}
                for item in st.session_state[cart_key]:
                    k = item.get('id')
                    if k in seen:
                        seen[k]['qty'] = float(seen[k].get('qty', 0)) + float(item.get('qty', 0))
                    else:
                        copy = dict(item)
                        seen[k] = copy
                        merged.append(copy)
                if len(merged) != len(st.session_state[cart_key]):
                    st.session_state[cart_key] = merged
                    st.rerun()
                for i, item in enumerate(st.session_state[cart_key]):
                    unit_price = price_map.get(item['id'], item.get('price', 0)) if price_map is not None else item.get('price', 0)
                    gross = unit_price * item['qty']
                    net = discount_fn(gross, item.get('cat')) if discount_fn else gross
                    cc1, cc2, cc3, cc4 = st.columns([3, 1, 1, 0.6])
                    with cc1:
                        st.write(f"**{item['name']}** — {unit_price:,.0f} ج.م")
                        if abs(gross - net) > 0.005:
                            st.caption(f"قبل الخصم: {gross:,.2f} ج.م — بعد الخصم: {net:,.2f} ج.م")
                        else:
                            st.caption("بدون خصم")
                    with cc2:
                        new_qty = st.number_input("العدد", min_value=0.1, value=float(item.get('qty', 1)), step=0.5, format="%.2f",
                                                  key=f"{key}_qty_{item.get('id')}_{i}", label_visibility="collapsed")
                        if float(new_qty) != float(item.get('qty', 1)):
                            st.session_state[cart_key][i]['qty'] = float(new_qty)
                            st.rerun()
                    with cc3: st.write(f"{net:,.2f} ج.م")
                    with cc4:
                        if st.button("🗑️", key=f"{key}_del_{i}"):
                            st.session_state[cart_key].pop(i)
                            st.rerun()
                if st.button("🧹 مسح الكل", key=f"{key}_clear"):
                    st.session_state[cart_key] = []
                    st.rerun()

        st.markdown("---")
        discounts = get_all_company_discounts(company_id)
        category_discounts = get_company_category_discounts(company_id)
        price_map = get_company_service_prices_map(company_id)
        def service_discount(cat):
            if cat is not None and int(cat) in category_discounts:
                return float(category_discounts[int(cat)])
            return float(discounts.get('care_services', 0))
        def cd(v, cat=None):
            return v * (1 - service_discount(cat) / 100)

        all_services = [s for s in get_priced_services(company_id)
                        if not normalize_service_name(s[1]).startswith('رسوم')]
        render_item_picker("🔍 كل الخدمات (مرور / فحوص / إجراءات / سونار …)", "careinv_all", all_services, "care_service_cart", discount_fn=cd, price_map=price_map)

        # (discounts/category_discounts/cd معرفين فوق عشان قائمة البنود)

        line_items = []
        stay_names = []
        total_days = 0.0
        for stay in st.session_state.get('care_stays', []):
            prices = get_company_inpatient_price(company_id, stay['id'])
            sdays = float(stay['days'])
            sname = stay['name']
            stay_names.append(f"{sname} ({sdays:g} يوم)")
            total_days += sdays
            room = prices[0] * sdays * (1 - discounts.get('room_stay', 0) / 100)
            sup = prices[1] * sdays * (1 - discounts.get('supervision', 0) / 100)
            nur = prices[2] * sdays * (1 - discounts.get('nursing', 0) / 100)
            line_items.append(("الإقامة", f"[{sdays:.2f}*{prices[0]:.2f} {sname}]", room))
            line_items.append(("إشراف طبي ورعاية", f"[{sdays:.2f}*{prices[1]:.2f} {sname}]", sup))
            line_items.append(("رعاية تمريضية", f"[{sdays:.2f}*{prices[2]:.2f} {sname}]", nur))
        # ===== العمليات الجراحية (أكبر عملية 100% والباقي 50%) =====
        profit_margin_percent = get_inpatient_setting('profit_margin_percent')
        surgeries = st.session_state.get('careinv_surgeries', [])
        if surgeries:
            anesthesia_percent = get_inpatient_setting('anesthesia_percent')
            assistant_percent = get_inpatient_setting('assistant_percent')
            # احسب الأتعاب الأساسية لكل عملية حسب أسعار الشركة
            calc = []
            for s in surgeries:
                conn = get_db_connection(); cur = conn.cursor()
                cur.execute('SELECT surgery_category_id FROM services WHERE id = %s', (s['service_id'],))
                cat_result = cur.fetchone(); cur.close(); conn.close()
                if cat_result and company_id:
                    prices_s = get_company_surgery_category_price(company_id, cat_result[0])
                    sf, rf = float(prices_s[0]), float(prices_s[1])
                else:
                    sf, rf = float(s.get('surgeon_fee', 0)), float(s.get('room_fee', 0))
                calc.append({'name': s['name'], 'category': s.get('category',''), 'surgeon_fee': sf, 'room_fee': rf})
            # الأكبر حسب أتعاب الجراح
            calc.sort(key=lambda x: x['surgeon_fee'], reverse=True)
            total_surgeon = 0.0
            total_room = 0.0
            surgeon_details = []
            room_details = []
            for idx, s in enumerate(calc):
                factor = 1.0 if idx == 0 else 0.5
                sf = s['surgeon_fee'] * factor
                rf = s['room_fee'] * factor
                total_surgeon += sf
                total_room += rf
                label = "100%" if idx == 0 else "50%"
                surgeon_details.append(f"{s['name']} ({label}) = {sf:,.2f}")
                room_details.append(f"{s['name']} ({label}) = {rf:,.2f}")
            line_items.append(("اتعاب جراح", "، ".join(surgeon_details), total_surgeon * (1 - discounts.get('surgeon', 0) / 100)))
            line_items.append(("فتح غرفة عمليات", "، ".join(room_details), total_room * (1 - discounts.get('room_operation', 0) / 100)))

            anesthesia_fee = total_surgeon * (anesthesia_percent / 100) if has_anesthesia else 0.0
            assistant_fee = total_surgeon * (assistant_percent / 100) if has_assistant else 0.0
            if has_anesthesia:
                line_items.append(("أجور تخدير", f"{anesthesia_percent:g}% من إجمالي أتعاب الجراح", anesthesia_fee * (1 - discounts.get('anesthesia', 0) / 100)))
            if has_assistant:
                line_items.append(("أجر مساعد جراح", f"{assistant_percent:g}% من إجمالي أتعاب الجراح", assistant_fee * (1 - discounts.get('assistant', 0) / 100)))

            if has_anesthesia and company_id:
                consultation = float(get_consultation_price(company_id))
                if consultation > 0:
                    # مرة واحدة للجلسة إذا وُجدت عملية غير بسيطة
                    non_simple = [s['name'] for s in calc if 'بسيط' not in str(s.get('category', '') or '')]
                    if non_simple:
                        consultation_d = consultation * (1 - discounts.get('consultation', 0) / 100)
                        line_items.append(("تشاور تخدير قبل وبعد العملية", "، ".join(non_simple), consultation_d))

        # شرائح ومنظار وسي آرم
        if has_plates and plates_value > 0:
            pv = plates_value * (1 - discounts.get('plates', 0) / 100)
            line_items.append(("شرائح ومسامير", "", pv))
            line_items.append((f"هامش ربح {int(profit_margin_percent)}%", "", pv * (profit_margin_percent / 100)))

        if has_scope and scope_value > 0:
            sv = scope_value * (1 - discounts.get('scope', 0) / 100)
            line_items.append(("المنظار", "", sv))

        if has_c_arm and company_id:
            c_arm_dict = {name: float(price) for name, price in get_company_c_arm_prices(company_id)}
            c_arm_discount = 1 - (discounts.get('c_arm', 0) / 100)
            if c_arm_device_count > 0:
                line_items.append(("جهاز السي آرم", f"عدد {c_arm_device_count}", c_arm_device_count * c_arm_dict.get('جهاز السي آرم', 0) * c_arm_discount))
            if c_arm_images_count > 0:
                line_items.append(("صور السي آرم", f"عدد {c_arm_images_count}", c_arm_images_count * c_arm_dict.get('صور السي آرم', 0) * c_arm_discount))
            if c_arm_tech_count > 0:
                line_items.append(("فني السي آرم", f"عدد {c_arm_tech_count}", c_arm_tech_count * c_arm_dict.get('فني السي آرم', 0) * c_arm_discount))

        # تحاليل يدوية (إضافية)
        if labs_manual > 0:
            labs_manual_d = labs_manual * (1 - discounts.get('labs', 0) / 100)
            line_items.append(("تحاليل (يدوي)", "", labs_manual_d))

        # بنود إضافية
        for item in st.session_state.get('careinv_extra_items', []):
            if item.get('name') and float(item.get('price', 0)) > 0:
                line_items.append((item['name'], "بند إضافي", float(item['price'])))

        fee_services = get_priced_services(company_id, [2], ['رسوم نقل جهاز', 'رسوم عمل الموجات'])
        fee_by_name = {s[1]: s[2] for s in fee_services}
        # fallback: لو الرسوم مش مسعّرة للشركة، استخدم أي سعر متاح
        needed_fees = [
            "رسوم نقل جهاز الدوبلر / السونار للقسم الداخلي أو العناية",
            "رسوم عمل الموجات الصوتية على القلب (ايكو) بالقسم",
        ]
        if any(n not in fee_by_name for n in needed_fees):
            conn = get_db_connection(); cur = conn.cursor()
            cur.execute("""SELECT s.name, bp.price FROM services s JOIN base_prices bp ON bp.service_id=s.id
                           WHERE s.name = ANY(%s) AND bp.price > 0 ORDER BY bp.company_id DESC""", (needed_fees,))
            for nm_fee, pr_fee in cur.fetchall():
                fee_by_name.setdefault(nm_fee, float(pr_fee))
            cur.close(); conn.close()
        # ضمان وجود أسعار افتراضية
        fee_by_name.setdefault("رسوم نقل جهاز الدوبلر / السونار للقسم الداخلي أو العناية", 350.0)
        fee_by_name.setdefault("رسوم عمل الموجات الصوتية على القلب (ايكو) بالقسم", 250.0)

        # تجميع بنود الفاتورة
        labs_total = 0.0
        sono_doppler_total = 0.0
        echo_total = 0.0
        visits_total = 0.0
        other_rad_total = 0.0
        proc_total = 0.0
        fee_groups = {}  # label -> {total, parts}
        rad_items = []
        proc_items = []
        visit_items = []
        labs_group = {}
        proc_group = {}
        rad_group = {}
        visit_group = {}

        for item in st.session_state.get('care_service_cart', []):
            nm = normalize_service_name(item['name'])
            cat = item.get('cat')
            unit_price = price_map.get(item['id'], item.get('price', 0))
            line_total = cd(unit_price * item['qty'], cat)

            is_lab = (cat == 10) or ('تحليل' in nm) or ('معمل' in nm)
            is_echo = any(k in nm for k in ['ايكو', 'إيكو', 'أيكو', 'echo']) or (('موجات' in nm and 'صوتي' in nm) and ('قلب' in nm))
            is_sono_doppler = ('دوبلر' in nm) or ('سونار' in nm) or (('موجات' in nm and 'صوتي' in nm) and not is_echo)
            is_visit = ('مرور' in nm) or ('استدعاء' in nm)
            rad_keywords = ['مقطعي', 'اشعه', 'أشعه', 'اشعات', 'أشعات', 'رنين', 'xray', 'x ray', 'صوره شعاع', 'صورة شعاع', 'صورة اشعه', 'صورة أشعة', 'بانوراما', 'ديكسا', 'dexa', 'ماموجرام', 'mammogram']
            # ملحق 5 (cat 6) يدخل الإجراءات؛ ملحق 13/14 (cat 11/12) يدخل فحوص الأشعة
            is_other_rad = ((cat in (11, 12)) or (cat != 6 and any(k in nm for k in rad_keywords))) and not (is_sono_doppler or is_echo)

            if is_lab:
                labs_total += line_total
                k = item['name']
                g = labs_group.setdefault(k, {'qty': 0, 'total': 0.0})
                g['qty'] += float(item.get('qty', 0))
                g['total'] += line_total
            elif is_visit:
                visits_total += line_total
                k = item['name']
                g = visit_group.setdefault(k, {'qty': 0, 'total': 0.0})
                g['qty'] += float(item['qty'])
                g['total'] += line_total
            elif is_other_rad:
                other_rad_total += line_total
                k = item['name']
                g = rad_group.setdefault(k, {'qty': 0, 'total': 0.0})
                g['qty'] += float(item['qty'])
                g['total'] += line_total
            else:
                # السونار/الدوبلر/الإيكو والخدمات الأخرى ضمن الإجراءات (الرسوم تظل منفصلة)
                proc_total += line_total
                k = item['name']
                g = proc_group.setdefault(k, {'qty': 0, 'total': 0.0})
                g['qty'] += float(item['qty'])
                g['total'] += line_total

            # رسوم الجهاز تُضاف تلقائياً (بنفس خصم بند الأشعة/الخدمة) - كل نوع في بند مستقل
            if is_echo:
                fee_name = "رسوم عمل الموجات الصوتية على القلب (ايكو) بالقسم"
                fee_label = "رسوم الإيكو"
                if fee_name in fee_by_name:
                    fg = fee_groups.setdefault(fee_label, {'total': 0.0, 'parts': []})
                    fg['total'] += cd(fee_by_name[fee_name] * item['qty'], cat)
                    fg['parts'].append(f"{item['qty']}×{fee_by_name[fee_name]:,.0f}")
            elif is_sono_doppler:
                # إجراءات تستخدم السونار كإرشاد (زي تركيب قسطرة) لا يُضاف لها رسوم نقل جهاز
                sono_fee_exempt = any(k in nm for k in ['قسطرة', 'قسطيره', 'كانيولا', 'كانولا'])
                if not sono_fee_exempt:
                    fee_name = "رسوم نقل جهاز الدوبلر / السونار للقسم الداخلي أو العناية"
                    if 'دوبلر' in nm:
                        fee_label = "رسوم الدوبلر"
                    elif ('موجات صوتي' in nm) and ('بطن' in nm or 'حوض' in nm):
                        fee_label = "رسوم موجات صوتية على البطن والحوض"
                    elif 'موجات صوتي' in nm:
                        fee_label = "رسوم الموجات الصوتية"
                    elif 'سونار' in nm:
                        fee_label = "رسوم السونار"
                    else:
                        fee_label = "رسوم السونار / الدوبلر"
                    if fee_name in fee_by_name:
                        fg = fee_groups.setdefault(fee_label, {'total': 0.0, 'parts': []})
                        fg['total'] += cd(fee_by_name[fee_name] * item['qty'], cat)
                        fg['parts'].append(f"{item['qty']}×{fee_by_name[fee_name]:,.0f}")

        if labs_total > 0:
            labs_note = "، ".join([f"{name} ×{v['qty']} = {v['total']:,.2f}" for name, v in labs_group.items()])
            line_items.append(("فحوص المعمل", labs_note, labs_total))
        # رسوم الأجهزة (كل نوع في بند منفصل)
        for fee_label, fg in fee_groups.items():
            if fg['total'] > 0:
                line_items.append((fee_label, " + ".join(fg['parts']), fg['total']))
        if visits_total > 0:
            visit_note = "، ".join([f"{name} ×{v['qty']} = {v['total']:,.2f}" for name, v in visit_group.items()])
            line_items.append(("المرور / الاستدعاء", visit_note if visit_note else "إجمالي المرور والاستدعاءات", visits_total))
        if other_rad_total > 0:
            rad_note = "، ".join([f"{name} ×{v['qty']} = {v['total']:,.2f}" for name, v in rad_group.items()])
            line_items.append(("فحوص الأشعة", rad_note if rad_note else "إجمالي الأشعة", other_rad_total))
        if proc_total > 0:
            proc_note = "، ".join([f"{name} ×{v['qty']} = {v['total']:,.2f}" for name, v in proc_group.items()])
            line_items.append(("الإجراءات", proc_note if proc_note else "إجمالي الإجراءات والخدمات", proc_total))

        if supplies > 0: line_items.append(("مستلزمات طبية", "", supplies))

        subtotal = sum(x[2] for x in line_items)
        service_pct = get_company_service_percent(company_id)
        service_fee = subtotal * service_pct / 100
        stamp = get_inpatient_setting('stamp_fee')
        grand = subtotal + service_fee + stamp + meds

        st.markdown("---")
        st.subheader("🧾 الفاتورة")
        rows_html = "".join(
            f"<tr><td>{n}" + (f"<div class='note' style='margin-top:4px;font-size:11px;color:#64748b'>{note}</div>" if note else "") + f"</td><td class='num'>{v:,.2f}</td></tr>"
            for n, note, v in line_items
        )
        css = """
        <style>
        .inv{background:#fff;color:#1e293b;padding:26px;border:1px solid #cbd5e1;border-radius:8px;direction:rtl;font-family:'Segoe UI',Tahoma,sans-serif;max-width:1000px;margin:auto}
        .inv h2{text-align:center;margin:0 0 6px;font-size:22px}
        .inv .sub{text-align:center;color:#64748b;margin-bottom:16px}
        .inv .meta{display:grid;grid-template-columns:repeat(3,1fr);gap:6px 18px;margin-bottom:18px;font-size:14px}
        .inv .meta b{color:#475569}
        .inv table{width:100%;border-collapse:collapse;font-size:14px}
        .inv th,.inv td{border:1px solid #e2e8f0;padding:8px;text-align:right}
        .inv th{background:#f1f5f9}
        .inv td.note{color:#64748b;font-size:12px}
        .inv td.num{font-weight:700;white-space:nowrap}
        .inv .tot{margin-top:14px;font-size:16px}
        .inv .tot div{display:flex;justify-content:space-between;padding:5px 0;border-bottom:1px dashed #e2e8f0}
        .inv .grand{font-size:22px;font-weight:900;color:#2563eb;border-top:2px solid #334155;border-bottom:none;margin-top:8px}
        </style>
        """
        stays_label = " + ".join(stay_names) if stay_names else "—"
        invoice_html = css + f"""
        <div class="inv">
          <h2>مستشفى عبد الله عيسى التخصصي</h2>
          <div class="sub">فاتورة موحدة — {stays_label}</div>
          <div class="meta">
            <div><b>إجمالي الأيام:</b> {total_days:g}</div>
            <div><b>الجهة المتعاقدة:</b> {company_name}</div>
          </div>
          <table>
            <thead><tr><th>نوع الخدمة</th><th>المبلغ</th></tr></thead>
            <tbody>{rows_html}</tbody>
          </table>
          <div class="tot">
            <div><span>الإجمالي</span><span>{subtotal:,.2f} ج.م</span></div>
            <div><span>خدمة ({service_pct:g}%)</span><span>{service_fee:,.2f} ج.م</span></div>
            <div><span>دمغة</span><span>{stamp:,.2f} ج.م</span></div>
            <div><span>الأدوية</span><span>{meds:,.2f} ج.م</span></div>
            <div class="grand"><span>الإجمالي المستحق</span><span>{grand:,.2f} ج.م</span></div>
          </div>
        </div>
        """
        st.markdown(invoice_html, unsafe_allow_html=True)
        st.download_button("⬇️ تنزيل الفاتورة HTML", data=invoice_html.encode("utf-8"),
                           file_name="care_invoice.html",
                           mime="text/html", key="careinv_download")
        st.success(f"💎 **الإجمالي المستحق: {grand:,.2f} ج.م**")


# ==================== إدارة الشركات ====================
elif st.session_state.is_admin and current_page == "🏢 إدارة الشركات":
    st.header("🏢 إدارة الشركات")
    with st.expander("➕ إضافة شركة جديدة", expanded=True):
        col1, col2 = st.columns([2, 1])
        with col1: company_name = st.text_input("اسم الشركة")
        with col2: contract_notes = st.text_area("تعليمات العقد (اختياري)")
        if st.button("💾 حفظ الشركة", type="primary"):
            if company_name:
                success, message = add_company(company_name, contract_notes)
                if success: flash_success(message); st.rerun()
                else: flash_error(message); st.rerun()
            else: flash_warning("⚠️ الرجاء إدخال اسم الشركة"); st.rerun()

    st.subheader("📋 قائمة الشركات المسجلة")
    companies_df = get_all_companies()
    if not companies_df.empty:
        st.dataframe(companies_df, column_config={"id": "الرقم", "name": "اسم الشركة", "contract_notes": "تعليمات العقد"}, hide_index=True, use_container_width=True)
        st.caption(f"إجمالي الشركات: {len(companies_df)}")
    else: st.info("📭 لا توجد شركات مسجلة بعد")


# ==================== إدارة الخدمات ====================
elif st.session_state.is_admin and current_page == "🧪 إدارة الخدمات":
    st.header("🧪 إدارة الخدمات")
    with st.expander("➕ إضافة خدمة جديدة", expanded=True):
        categories_df = get_all_categories()
        if categories_df.empty: st.error("❌ لا توجد تصنيفات. يجب أن تكون التصنيفات موجودة مسبقاً.")
        else:
            col1, col2 = st.columns(2)
            with col1:
                category_name = st.selectbox("اختر التصنيف (الملحق)", categories_df['name'].tolist())
                category_id = int(categories_df[categories_df['name'] == category_name]['id'].values[0])
            with col2: service_name = st.text_input("اسم الخدمة الجديدة")
            if st.button("💾 حفظ الخدمة", type="primary"):
                if service_name:
                    success, message = add_service(category_id, service_name)
                    if success: flash_success(message); st.rerun()
                    else: flash_warning(message); st.rerun()
                else: flash_warning("⚠️ الرجاء إدخال اسم الخدمة"); st.rerun()

    st.subheader("📋 قائمة الخدمات المسجلة")
    conn = get_db_connection()
    services_df = pd.read_sql_query('''
        SELECT s.id, c.name as category_name, s.name as service_name, CASE WHEN bp.service_id IS NOT NULL THEN '✅' ELSE '❌' END as has_price
        FROM services s JOIN categories c ON c.id = s.category_id LEFT JOIN base_prices bp ON bp.service_id = s.id
        GROUP BY s.id, c.name, s.name, bp.service_id ORDER BY c.name, s.name
    ''', conn)
    conn.close()

    if not services_df.empty:
        st.dataframe(services_df[['category_name', 'service_name', 'has_price']], column_config={"category_name": "التصنيف", "service_name": "اسم الخدمة", "has_price": "مسعرة"}, hide_index=True, use_container_width=True)
        st.markdown("---"); st.subheader("🗑️ حذف خدمة")
        service_options = {f"{row['service_name']} ({row['category_name']})": row['id'] for _, row in services_df.iterrows()}
        selected_service_display = st.selectbox("اختر الخدمة لحذفها", list(service_options.keys()), key="delete_service_select")
        selected_service_id = service_options[selected_service_display]
        selected_row = services_df[services_df['id'] == selected_service_id].iloc[0]
        st.info(f"📌 **الخدمة:** {selected_row['service_name']} | **التصنيف:** {selected_row['category_name']} | **مسعرة:** {selected_row['has_price']}")

        if st.button("🗑️ حذف الخدمة", type="secondary"):
            if selected_row['has_price'] == '✅':
                st.session_state.show_companies_to_delete = True; st.session_state.service_to_delete = selected_service_id; st.rerun()
            else:
                success, message = delete_service(selected_service_id)
                if success: flash_success(message); st.rerun()
                else: flash_error(message); st.rerun()

        if st.session_state.get('show_companies_to_delete', False) and st.session_state.get('service_to_delete') == selected_service_id:
            conn = get_db_connection(); cur = conn.cursor()
            cur.execute('SELECT c.id, c.name, bp.price FROM base_prices bp JOIN companies c ON c.id = bp.company_id WHERE bp.service_id = %s AND bp.price IS NOT NULL ORDER BY c.name', (selected_service_id,))
            companies_list = cur.fetchall(); cur.close(); conn.close()

            if companies_list:
                st.warning(f"⚠️ هذه الخدمة مسعّرة في {len(companies_list)} شركة. احذف الأسعار أولاً:")
                for company_id, company_name, price in companies_list:
                    col1, col2, col3 = st.columns([3, 1, 1])
                    with col1: st.write(f"🏢 **{company_name}**")
                    with col2: st.write(f"{price:,.2f} ج.م")
                    with col3:
                        if st.button("🗑️ حذف", key=f"del_btn_{company_id}_{selected_service_id}"):
                            conn = get_db_connection(); cur = conn.cursor()
                            cur.execute('DELETE FROM base_prices WHERE company_id = %s AND service_id = %s', (company_id, selected_service_id))
                            conn.commit(); st.cache_data.clear(); cur.close(); conn.close()
                            flash_success(f"✅ تم حذف سعر '{selected_row['service_name']}' من شركة '{company_name}'!"); st.rerun()
                st.info("💡 بعد حذف كل الأسعار، اضغط على '🗑️ حذف الخدمة' لحذفها نهائياً")
            else:
                st.session_state.show_companies_to_delete = False; success, message = delete_service(selected_service_id)
                if success: flash_success(message); st.rerun()
                else: flash_error(message); st.rerun()

            if st.button("❌ إغلاق", key="close_companies"): st.session_state.show_companies_to_delete = False; st.rerun()
    else: st.info("📭 لا توجد خدمات مسجلة بعد")

    # ==================== تعديل ملحق (تصنيف) خدمة ====================
    st.markdown("---")
    st.subheader("✏️ تعديل ملحق (تصنيف) خدمة")
    st.caption("بيغيّر الملحق اللي الخدمة تابعة له مع الاحتفاظ بأسعارها. خلي بالك: الخصومات مرتبطة بالملحق، فهتتغير تلقائيًا على الخدمة بعد النقل.")

    categories_edit_df = get_all_categories()
    if categories_edit_df.empty:
        st.info("📭 لا توجد ملاحق (تصنيفات) مسجلة.")
    else:
        conn = get_db_connection()
        edit_services_df = pd.read_sql_query('''
            SELECT s.id, c.name as category_name, s.name as service_name
            FROM services s JOIN categories c ON c.id = s.category_id
            ORDER BY c.name, s.name
        ''', conn)
        conn.close()

        if edit_services_df.empty:
            st.info("📭 لا توجد خدمات مسجلة بعد")
        else:
            edit_options = {f"{row['service_name']} ({row['category_name']})": row['id'] for _, row in edit_services_df.iterrows()}
            selected_edit_display = st.selectbox("🔍 اختر الخدمة اللي عايز تعدّل ملحقها", list(edit_options.keys()), key="edit_category_service_select")
            edit_service_id = edit_options[selected_edit_display]
            edit_row = edit_services_df[edit_services_df['id'] == edit_service_id].iloc[0]

            cat_name_to_id = {row['name']: int(row['id']) for _, row in categories_edit_df.iterrows()}
            cat_names_list = list(cat_name_to_id.keys())
            current_index = cat_names_list.index(edit_row['category_name']) if edit_row['category_name'] in cat_names_list else 0

            col1, col2 = st.columns(2)
            with col1:
                st.text_input("📁 الملحق الحالي", value=edit_row['category_name'], disabled=True)
            with col2:
                new_category_name = st.selectbox("➡️ الملحق الجديد", cat_names_list, index=current_index, key=f"new_category_{edit_service_id}")

            new_category_id = cat_name_to_id[new_category_name]
            current_category_id = cat_name_to_id.get(edit_row['category_name'])

            if new_category_id == current_category_id:
                st.info("ℹ️ الخدمة موجودة بالفعل في نفس الملحق.")
            else:
                confirm_move = st.checkbox("✅ متأكد إنك عايز تنقل الخدمة للملحق الجديد؟", key=f"confirm_move_{edit_service_id}")
                if st.button("💾 حفظ الملحق الجديد", type="primary", key=f"save_category_{edit_service_id}"):
                    if not confirm_move:
                        flash_warning("⚠️ لازم تأكد عملية النقل الأول")
                        st.rerun()
                    else:
                        success, message = update_service_category(edit_service_id, new_category_id)
                        if success:
                            st.toast(f"✅ {edit_row['service_name']} انتقلت لملحق {new_category_name}", icon="🎉")
                            flash_success(message)
                        else:
                            flash_error(message)
                        st.rerun()


# ==================== إدارة الخصومات ====================
elif st.session_state.is_admin and current_page == "🏷️ إدارة الخصومات":
    st.header("🏷️ إدارة خصومات الشركات (مصفوفة الملاحق)")
    
    companies_df = get_all_companies()
    categories_df = get_all_categories()
    
    if companies_df.empty or categories_df.empty:
        st.warning("⚠️ يجب أن يكون لديك شركات وتصنيفات مسجلة أولاً.")
    else:
        company_name = st.selectbox("🏢 اختر الشركة المراد تعديل خصوماتها:", companies_df['name'].tolist())
                
        if company_name:
            company_id = int(companies_df[companies_df['name'] == company_name]['id'].values[0])
            st.markdown("---")
            st.subheader(f"📋 خصومات شركة: {company_name}")
            
            st.info("💡 **حركة سريعة:** لو الشركة واخدة خصم شامل ماعدا كام ملحق، استخدم الأدوات دي عشان تملأ الجدول أوتوماتيك.")
            
            with st.expander("🪄 تطبيق خصم شامل مع استثناءات", expanded=True):
                col_bulk1, col_bulk2, col_bulk3 = st.columns([1, 2, 1])
                with col_bulk1:
                    bulk_discount = st.number_input("النسبة الشاملة (%)", min_value=0.0, max_value=100.0, value=0.0, step=0.5)
                with col_bulk2:
                    exceptions = st.multiselect("الملاحق المستثناة (لن يطبق عليها الخصم):", categories_df['name'].tolist())
                with col_bulk3:
                    st.write("")
                    st.write("")
                    if st.button("🪄 تطبيق على الكل", use_container_width=True):
                        if 'discount_matrix_data' not in st.session_state:
                            st.session_state.discount_matrix_data = {}
                        
                        for cat_id, cat_name in zip(categories_df['id'], categories_df['name']):
                            if cat_name in exceptions:
                                st.session_state.discount_matrix_data[int(cat_id)] = 0.0
                            else:
                                st.session_state.discount_matrix_data[int(cat_id)] = bulk_discount
                        st.rerun()

            st.markdown("---")
            
            conn = get_db_connection()
            cur = conn.cursor()
            
            cur.execute('''
                SELECT c.id, c.name, COUNT(s.id) as service_count
                FROM categories c
                LEFT JOIN services s ON s.category_id = c.id
                GROUP BY c.id, c.name
                ORDER BY c.id
            ''')
            categories_with_counts = cur.fetchall()
            
            cur.execute('SELECT category_id, discount_percent FROM discounts WHERE company_id = %s', (company_id,))
            current_discounts = dict(cur.fetchall())
            cur.close()
            conn.close()
            
            matrix_data = []
            for cat_id, cat_name, service_count in categories_with_counts:
                if 'discount_matrix_data' in st.session_state and int(cat_id) in st.session_state.discount_matrix_data:
                    discount_val = st.session_state.discount_matrix_data[int(cat_id)]
                else:
                    discount_val = current_discounts.get(cat_id, 0.0)
                    
                matrix_data.append({
                    "ID": cat_id,
                    "الملحق (التصنيف)": cat_name,
                    "عدد الخدمات": service_count,
                    "نسبة الخصم (%)": discount_val
                })
                
            df_matrix = pd.DataFrame(matrix_data)
            
            edited_df = st.data_editor(
                df_matrix,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "ID": None,
                    "الملحق (التصنيف)": st.column_config.TextColumn("الملحق (التصنيف)", disabled=True, width="large"),
                    "عدد الخدمات": st.column_config.NumberColumn("عدد الخدمات", disabled=True, width="small"),
                    "نسبة الخصم (%)": st.column_config.NumberColumn("نسبة الخصم (%)", min_value=0.0, max_value=100.0, step=0.5, format="%.1f", width="medium")
                },
                key=f"editor_{company_id}"
            )
            
            st.markdown("---")
            
            if st.button("💾 حفظ جميع الخصومات", type="primary", use_container_width=True):
                conn = get_db_connection()
                cur = conn.cursor()
                saved_count = 0
                
                try:
                    for _, row in edited_df.iterrows():
                        cat_id = int(row['ID'])
                        discount_val = float(row['نسبة الخصم (%)'])
                        
                        if discount_val > 0:
                            cur.execute('''
                                INSERT INTO discounts (company_id, category_id, discount_percent)
                                VALUES (%s, %s, %s)
                                ON CONFLICT (company_id, category_id)
                                DO UPDATE SET discount_percent = EXCLUDED.discount_percent
                            ''', (company_id, cat_id, discount_val))
                            saved_count += 1
                        else:
                            cur.execute('DELETE FROM discounts WHERE company_id = %s AND category_id = %s', (company_id, cat_id))
                            
                    conn.commit()
                    st.cache_data.clear()
                    
                    if 'discount_matrix_data' in st.session_state:
                        del st.session_state.discount_matrix_data
                        
                    st.toast(f"✅ تم الحفظ بنجاح لـ {company_name}", icon="🎉")
                    flash_success(f"✅ تم تحديث خصومات {company_name} بنجاح!")
                    st.rerun()
                except Exception as e:
                    conn.rollback()
                    flash_error(f"❌ حدث خطأ أثناء الحفظ: {e}")
                    st.rerun()
                finally:
                    cur.close()
                    conn.close()


# ==================== إعدادات القسم الداخلي ====================
elif st.session_state.is_admin and current_page == "⚙️ إعدادات القسم الداخلي":
    st.header("⚙️ إعدادات القسم الداخلي")
    tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs(["⚙️ الإعدادات الثابتة", "🛏️ أسعار الإقامة", "🔪 أسعار تصنيفات العمليات", "🩻 أسعار السي آرم", "💬 سعر التشاور لكل شركة", "🏷️ خصومات البنود"])

    with tab1:
        st.subheader("⚙️ الإعدادات الثابتة")
        settings = get_all_inpatient_settings()
        with st.form(key="settings_form"):
            new_values = {}
            for key, value, description in settings:
                col1, col2 = st.columns([3, 1])
                with col1: st.write(f"**{description or key}**")
                with col2: new_values[key] = st.number_input("القيمة", min_value=0.0, value=float(value), step=0.5, format="%.2f", key=f"setting_{key}", label_visibility="collapsed")
            submit_settings = st.form_submit_button("💾 حفظ الإعدادات", type="primary", use_container_width=True)
        if submit_settings:
            for key, val in new_values.items(): update_inpatient_setting(key, val)
            flash_success("✅ تم حفظ الإعدادات بنجاح!"); st.rerun()

    with tab2:
        st.subheader("🛏️ أسعار الإقامة والرعاية")
        companies_df = get_all_companies()
        if companies_df.empty: st.warning("⚠️ لا توجد شركات مسجلة.")
        else:
            company_name = st.selectbox("🏢 اختر الشركة", companies_df['name'].tolist(), key="inpatient_company")
            company_id = int(companies_df[companies_df['name'] == company_name]['id'].values[0])
            st.markdown("---")
            inpatient_services = get_inpatient_services()
            if not inpatient_services: st.warning("⚠️ لا توجد أنواع إقامة مسجلة.")
            else:
                with st.form(key=f"inpatient_prices_form_{company_id}"):
                    inpatient_values = {}
                    for row in inpatient_services:
                        room_id, room_type = row[0], row[1]
                        prices = get_company_inpatient_price(company_id, room_id)
                        st.markdown(f"### 🛏️ {room_type}")
                        col1, col2, col3 = st.columns(3)
                        with col1: new_room = st.number_input("سعر الغرفة", min_value=0.0, value=float(prices[0]), step=50.0, format="%.2f", key=f"room_{company_id}_{room_id}")
                        with col2: new_sup = st.number_input("الإشراف الطبي", min_value=0.0, value=float(prices[1]), step=10.0, format="%.2f", key=f"sup_{company_id}_{room_id}")
                        with col3: new_nursing = st.number_input("التمريض المركّز", min_value=0.0, value=float(prices[2]), step=10.0, format="%.2f", key=f"nursing_{company_id}_{room_id}")
                        inpatient_values[room_id] = (new_room, new_sup, new_nursing)
                        st.markdown("---")
                    submit_inpatient = st.form_submit_button(f"💾 حفظ أسعار الإقامة لشركة {company_name}", type="primary", use_container_width=True)
                if submit_inpatient:
                    saved = 0
                    for room_id, (rp, ms, nc) in inpatient_values.items():
                        if update_company_inpatient_price(company_id, room_id, rp, ms, nc)[0]: saved += 1
                    flash_success(f"✅ تم حفظ أسعار {saved} نوع إقامة لشركة {company_name} بنجاح!"); st.rerun()

    with tab3:
        st.subheader("🔪 أسعار تصنيفات العمليات")
        companies_df = get_all_companies()
        if companies_df.empty: st.warning("⚠️ لا توجد شركات مسجلة.")
        else:
            company_name = st.selectbox("🏢 اختر الشركة", companies_df['name'].tolist(), key="surgery_company")
            company_id = int(companies_df[companies_df['name'] == company_name]['id'].values[0])
            st.markdown("---")
            surgery_categories = get_all_surgery_categories()
            if not surgery_categories: st.warning("⚠️ لا توجد تصنيفات مسجلة.")
            else:
                with st.form(key=f"surgery_cat_form_{company_id}"):
                    cat_values = {}
                    for row in surgery_categories:
                        cat_id, cat_name = row[0], row[1]
                        prices = get_company_surgery_category_price(company_id, cat_id)
                        st.markdown(f"### 🔪 {cat_name}")
                        col1, col2 = st.columns(2)
                        with col1: new_surgeon = st.number_input("اتعاب الجراح", min_value=0.0, value=float(prices[0]), step=500.0, format="%.2f", key=f"surgeon_{company_id}_{cat_id}")
                        with col2: new_room = st.number_input("فتح غرفة العمليات", min_value=0.0, value=float(prices[1]), step=100.0, format="%.2f", key=f"roomfee_{company_id}_{cat_id}")
                        cat_values[cat_id] = (new_surgeon, new_room)
                        st.markdown("---")
                    submit_cat = st.form_submit_button(f"💾 حفظ أسعار التصنيفات لشركة {company_name}", type="primary", use_container_width=True)
                if submit_cat:
                    saved = 0
                    for cat_id, (sf, rf) in cat_values.items():
                        if update_company_surgery_category_price(company_id, cat_id, sf, rf)[0]: saved += 1
                    flash_success(f"✅ تم حفظ أسعار {saved} تصنيف لشركة {company_name} بنجاح!"); st.rerun()

    with tab4:
        st.subheader("🩻 أسعار السي آرم")
        companies_df = get_all_companies()
        if companies_df.empty: st.warning("⚠️ لا توجد شركات مسجلة.")
        else:
            company_name = st.selectbox("🏢 اختر الشركة", companies_df['name'].tolist(), key="c_arm_company")
            company_id = int(companies_df[companies_df['name'] == company_name]['id'].values[0])
            st.markdown("---")
            c_arm_prices = get_company_c_arm_prices(company_id)
            with st.form(key=f"c_arm_form_{company_id}"):
                c_arm_values = {}
                for item_name, price in c_arm_prices:
                    col1, col2 = st.columns([3, 1])
                    with col1: st.write(f"**{item_name}**")
                    with col2: c_arm_values[item_name] = st.number_input("السعر", min_value=0.0, value=float(price), step=1.0, format="%.2f", key=f"c_arm_{company_id}_{item_name}", label_visibility="collapsed")
                submit_c_arm = st.form_submit_button(f"💾 حفظ أسعار السي آرم لشركة {company_name}", type="primary", use_container_width=True)
            if submit_c_arm:
                saved = 0
                for item_name, price in c_arm_values.items():
                    if update_company_c_arm_price(company_id, item_name, price)[0]: saved += 1
                flash_success(f"✅ تم حفظ أسعار {saved} بند لشركة {company_name} بنجاح!"); st.rerun()

    with tab5:
        st.subheader("💬 سعر التشاور لكل شركة")
        companies_df = get_all_companies()
        if companies_df.empty: st.warning("⚠️ لا توجد شركات مسجلة.")
        else:
            with st.form(key="consultation_form"):
                consultation_values = {}
                for _, row in companies_df.iterrows():
                    c_id, c_name = int(row['id']), row['name']
                    current_price = get_consultation_price(c_id)
                    col1, col2 = st.columns([3, 1])
                    with col1: st.write(f"🏢 **{c_name}**")
                    with col2: consultation_values[c_id] = st.number_input("السعر", min_value=0.0, value=float(current_price), step=5.0, format="%.2f", key=f"consultation_{c_id}", label_visibility="collapsed")
                submit_consultation = st.form_submit_button("💾 حفظ أسعار التشاور", type="primary", use_container_width=True)
            if submit_consultation:
                saved = 0
                for c_id, price in consultation_values.items():
                    if update_consultation_price(c_id, price)[0]: saved += 1
                flash_success(f"✅ تم حفظ أسعار {saved} شركة بنجاح!"); st.rerun()

    with tab6:
        st.subheader("🏷️ خصومات البنود لكل شركة")
        companies_df = get_all_companies()
        if companies_df.empty: st.warning("⚠️ لا توجد شركات مسجلة.")
        else:
            company_name = st.selectbox("🏢 اختر الشركة", companies_df['name'].tolist(), key="discount_company")
            company_id = int(companies_df[companies_df['name'] == company_name]['id'].values[0])
            st.markdown("---")
            with st.form(key=f"discounts_form_{company_id}"):
                discount_values = {}
                for item_key, item_label in INPATIENT_DISCOUNT_ITEMS.items():
                    current_discount = get_all_company_discounts(company_id).get(item_key, 0)
                    col1, col2 = st.columns([3, 1])
                    with col1: st.write(f"**{item_label}**")
                    with col2: discount_values[item_key] = st.number_input("نسبة الخصم %", min_value=0.0, max_value=100.0, value=float(current_discount), step=0.5, format="%.1f", key=f"disc_{company_id}_{item_key}", label_visibility="collapsed")
                submit_discounts = st.form_submit_button(f"💾 حفظ الخصومات لشركة {company_name}", type="primary", use_container_width=True)
            if submit_discounts:
                saved = 0
                for item_key, discount in discount_values.items():
                    if update_company_item_discount(company_id, item_key, discount)[0]: saved += 1
                flash_success(f"✅ تم حفظ خصومات {saved} بند لشركة {company_name} بنجاح!"); st.rerun()


# ==================== عرض البيانات ====================
elif st.session_state.is_admin and current_page == "📊 عرض البيانات":
    st.header("📊 عرض جميع البيانات")
    tab1, tab2, tab3, tab4, tab5 = st.tabs(["🏢 الشركات", "🧪 الخدمات", "💰 الأسعار", "🏷️ الخصومات", "🔪 العمليات الجراحية"])
    with tab1:
        companies_df = get_all_companies()
        if not companies_df.empty: st.dataframe(companies_df, hide_index=True, use_container_width=True)
        else: st.info("لا توجد بيانات")
    with tab2:
        conn = get_db_connection()
        services_df = pd.read_sql_query('SELECT s.id, c.name as category, s.name as service, s.classification FROM services s JOIN categories c ON c.id = s.category_id ORDER BY c.name, s.name', conn)
        conn.close()
        if not services_df.empty: st.dataframe(services_df, hide_index=True, use_container_width=True)
        else: st.info("لا توجد بيانات")
    with tab3:
        conn = get_db_connection()
        prices_df = pd.read_sql_query('SELECT c.name as company, s.name as service, bp.price FROM base_prices bp JOIN companies c ON c.id = bp.company_id JOIN services s ON s.id = bp.service_id ORDER BY c.name, s.name', conn)
        conn.close()
        if not prices_df.empty: st.dataframe(prices_df, hide_index=True, use_container_width=True)
        else: st.info("لا توجد بيانات")
    with tab4:
        conn = get_db_connection()
        discounts_df = pd.read_sql_query('SELECT c.name as company, cat.name as category, d.discount_percent FROM discounts d JOIN companies c ON c.id = d.company_id JOIN categories cat ON cat.id = d.category_id ORDER BY c.name, cat.name', conn)
        conn.close()
        if not discounts_df.empty: st.dataframe(discounts_df, hide_index=True, use_container_width=True)
        else: st.info("لا توجد بيانات")
    with tab5:
        conn = get_db_connection()
        surgery_df = pd.read_sql_query('''
            SELECT s.name as service, sc.name as category, sc.surgeon_fee, sc.room_fee, (sc.surgeon_fee * 0.20) as anesthesia, (sc.surgeon_fee * 0.10) as assistant,
                   (sc.surgeon_fee + sc.room_fee + (sc.surgeon_fee * 0.20) + (sc.surgeon_fee * 0.10)) as total
            FROM services s JOIN surgery_categories sc ON sc.id = s.surgery_category_id ORDER BY sc.name, s.name
        ''', conn)
        conn.close()
        if not surgery_df.empty: st.dataframe(surgery_df, hide_index=True, use_container_width=True)
        else: st.info("لا توجد عمليات جراحية مسجلة")


# ==================== رفع لائحة أسعار ====================
elif st.session_state.is_admin and current_page == "📤 رفع لائحة أسعار":
    st.header("📤 رفع لائحة أسعار من Excel")
    companies_df = get_all_companies()
    if companies_df.empty: st.warning("⚠️ يجب إضافة شركات أولاً قبل رفع اللائحة.")
    else:
        company_name = st.selectbox("🏢 اختر الشركة", companies_df['name'].tolist())
        company_id = int(companies_df[companies_df['name'] == company_name]['id'].values[0])
        uploaded_file = st.file_uploader("📂 اختر ملف Excel", type=['xlsx', 'xls'])
        if uploaded_file is not None:
            try:
                df = pd.read_excel(uploaded_file)
                st.success(f"✅ تم قراءة الملف: {len(df)} صف")
                st.subheader("📋 عينة من البيانات")
                st.dataframe(df.head(10), use_container_width=True)
                if st.button("🚀 رفع الأسعار", type="primary"):
                    with st.spinner("جاري رفع الأسعار..."):
                        uploaded, not_found, errors = upload_price_list_from_excel(df, company_id)
                        if uploaded or not_found or errors:
                            flash_success("تمت عملية الرفع بنجاح!"); st.rerun()
                        else: flash_warning("لم يتم رفع أي أسعار. تأكد من البيانات."); st.rerun()
            except Exception as e: flash_error(f"❌ خطأ في قراءة الملف: {e}"); st.rerun()

        if 'uploaded' in locals():
            st.subheader("📊 نتائج الرفع")
            col1, col2, col3 = st.columns(3)
            with col1: st.metric("✅ تم رفعها", len(uploaded))
            with col2: st.metric("❌ غير موجودة", len(not_found))
            with col3: st.metric("⚠️ أخطاء", len(errors))
            if uploaded:
                st.subheader("✅ الخدمات التي تم رفعها")
                st.dataframe(pd.DataFrame(uploaded), use_container_width=True)
            if not_found:
                st.subheader("❌ الخدمات غير الموجودة في النظام")
                for service in not_found[:50]: st.write(f"- {service}")
                if len(not_found) > 50: st.write(f"... و {len(not_found) - 50} خدمات أخرى")
            if errors:
                st.subheader("⚠️ الأخطاء")
                for error in errors: st.error(error)


# ==================== تعديل الأسعار الفردية ====================
elif st.session_state.is_admin and current_page == "✏️ تعديل الأسعار الفردية":
    st.header("✏️ تسعير خدمة لأكتر من شركة")
    st.markdown("**📌 التعليمات:**\n- اختر الخدمة\n- هتظهرلك كل الشركات مع خانة السعر\n- ادخل السعر لكل شركة عاوزها\n- اضغط '💾 حفظ جميع الأسعار' مرة واحدة")
    services_df = get_all_services()

    if services_df.empty: st.warning("⚠️ لا توجد خدمات مسجلة.")
    else:
        service_name = st.selectbox("🔍 اختر الخدمة", services_df['name'].tolist())
        service_id = int(services_df[services_df['name'] == service_name]['id'].values[0])

        conn = get_db_connection(); cur = conn.cursor()
        cur.execute('SELECT c.id, c.name, bp.price FROM companies c LEFT JOIN base_prices bp ON bp.company_id = c.id AND bp.service_id = %s ORDER BY c.name', (service_id,))
        companies_data = cur.fetchall(); cur.close(); conn.close()

        if not companies_data: st.warning("⚠️ لا توجد شركات مسجلة.")
        else:
            df_companies = pd.DataFrame(companies_data, columns=['ID', 'الشركة', 'السعر'])
            df_companies['السعر'] = df_companies['السعر'].fillna(0.0)

            st.markdown("---")
            st.subheader(f"📋 تسعير الخدمة: {service_name}")
            
            search_query = st.text_input("🔍 ابحث عن شركة بالاسم:", placeholder="اكتب جزءاً من اسم الشركة (مثلاً: المصرية، وادي...)").strip()
            
            if search_query:
                filtered_df = df_companies[df_companies['الشركة'].str.contains(search_query, case=False, na=False)]
            else:
                filtered_df = df_companies

            if filtered_df.empty:
                st.info("لا توجد شركات مطابقة لبحثك.")
            else:
                st.caption(f"تم العثور على {len(filtered_df)} شركة.")
                
                edited_df = st.data_editor(
                    filtered_df,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "ID": None, 
                        "الشركة": st.column_config.TextColumn("الشركة", disabled=True),
                        "السعر": st.column_config.NumberColumn("السعر (ج.م)", min_value=0.0, step=1.0, format="%.2f")
                    }
                )

                st.markdown("---")
                
                if st.button("💾 حفظ جميع الأسعار", type="primary", use_container_width=True):
                    conn = get_db_connection()
                    cur = conn.cursor()
                    saved_count = 0
                    
                    for index, row in edited_df.iterrows():
                        c_id = int(row['ID'])
                        new_price = row['السعر']
                        if new_price is not None and new_price > 0:
                            cur.execute('''
                                INSERT INTO base_prices (company_id, service_id, price)
                                VALUES (%s, %s, %s)
                                ON CONFLICT (company_id, service_id)
                                DO UPDATE SET price = EXCLUDED.price
                            ''', (c_id, service_id, new_price))
                            saved_count += 1
                    
                    conn.commit()
                    st.cache_data.clear()
                    cur.close()
                    conn.close()

                    if saved_count > 0:
                        flash_success(f"✅ تم حفظ أسعار {saved_count} شركة بنجاح!")
                        st.rerun()
                    else:
                        flash_warning("ℹ️ لم يتم تغيير أي سعر.")
                        st.rerun()
