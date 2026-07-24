from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_file
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import datetime
from functools import wraps
import os, io, uuid, requests

# Carrega .env (útil no desenvolvimento local; no Render as variáveis vêm do painel)
try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path='.env', override=False)
except ImportError:
    pass

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'taskai-chave-padrao-mude-em-producao')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 6 * 1024 * 1024  # 6MB, cobre upload de avatar

# Suporte SQLite (local) e PostgreSQL (Render/produção)
db_url = os.environ.get('DATABASE_URL', 'sqlite:///taskmanager.db')
if db_url.startswith('postgres://'):
    db_url = db_url.replace('postgres://', 'postgresql://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = db_url

db = SQLAlchemy(app)

BASE_DIR    = os.path.abspath(os.path.dirname(__file__))
AVATAR_DIR  = os.path.join(BASE_DIR, 'static', 'uploads', 'avatars')
REPORT_DIR  = os.path.join(BASE_DIR, 'static', 'uploads', 'reports')
os.makedirs(AVATAR_DIR, exist_ok=True)
os.makedirs(REPORT_DIR, exist_ok=True)

# ═══════════════════════════ CONFIG DE PLANOS / IA ═════════════════════════════

# Limite de mensagens diárias por tipo de conta (plano gratuito)
AI_LIMIT_COMUM      = int(os.environ.get('AI_LIMIT_COMUM', 15))
AI_LIMIT_CORP_FREE  = int(os.environ.get('AI_LIMIT_CORP_FREE', 60))
FREE_EMPLOYEE_LIMIT = int(os.environ.get('FREE_EMPLOYEE_LIMIT', 3))

# IA — Groq (chave gratuita, sem cartão, em console.groq.com/keys)
GROQ_API_KEY = os.environ.get('GROQ_API_KEY', '')
GROQ_MODEL   = os.environ.get('GROQ_MODEL', 'openai/gpt-oss-120b')
GROQ_URL     = 'https://api.groq.com/openai/v1/chat/completions'

ALLOWED_AVATAR_EXT = {'png', 'jpg', 'jpeg', 'webp'}

# ═══════════════════════════════ DATA/HORA PT-BR ═══════════════════════════════

MESES_PT = ['janeiro','fevereiro','março','abril','maio','junho','julho',
            'agosto','setembro','outubro','novembro','dezembro']
DIAS_PT  = ['segunda-feira','terça-feira','quarta-feira','quinta-feira',
            'sexta-feira','sábado','domingo']

def agora_br():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo('America/Sao_Paulo'))
    except Exception:
        return datetime.utcnow()

def data_extenso(dt):
    return f"{DIAS_PT[dt.weekday()]}, {dt.day} de {MESES_PT[dt.month-1]} de {dt.year} às {dt.strftime('%H:%M')}"

def hoje_str():
    return agora_br().strftime('%Y-%m-%d')

# ═══════════════════════════════ MODELS ═══════════════════════════════════════

class User(db.Model):
    __tablename__ = 'users'
    id            = db.Column(db.Integer, primary_key=True)
    username      = db.Column(db.String(80), nullable=False)
    email         = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    account_type  = db.Column(db.String(20), default='comum')   # comum | corporativo
    plan          = db.Column(db.String(20), default='free')    # free | pro (upgrade simulado)
    avatar_path   = db.Column(db.String(255), nullable=True)
    avatar_color  = db.Column(db.String(20), default='#2563eb')
    theme         = db.Column(db.String(10), default='dark')    # dark | light
    ai_msgs_used  = db.Column(db.Integer, default=0)
    ai_msgs_date  = db.Column(db.String(10), default='')
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)

    tasks         = db.relationship('Task', backref='owner', lazy=True, cascade='all, delete-orphan')
    employees     = db.relationship('Employee', backref='owner', lazy=True, cascade='all, delete-orphan')
    conversations = db.relationship('Conversation', backref='owner', lazy=True, cascade='all, delete-orphan')
    notifications = db.relationship('Notification', backref='owner', lazy=True, cascade='all, delete-orphan')

    def to_dict(self):
        return {
            'id': self.id, 'username': self.username, 'email': self.email,
            'account_type': self.account_type, 'plan': self.plan,
            'avatar_url': ('/static/uploads/avatars/' + self.avatar_path) if self.avatar_path else None,
            'avatar_color': self.avatar_color, 'theme': self.theme,
        }

    def ai_limit(self):
        if self.account_type == 'corporativo':
            return None if self.plan == 'pro' else AI_LIMIT_CORP_FREE
        return None if self.plan == 'pro' else AI_LIMIT_COMUM

    def ai_remaining(self):
        self._reset_ai_counter_if_new_day()
        lim = self.ai_limit()
        if lim is None:
            return None
        return max(0, lim - self.ai_msgs_used)

    def _reset_ai_counter_if_new_day(self):
        t = hoje_str()
        if self.ai_msgs_date != t:
            self.ai_msgs_date = t
            self.ai_msgs_used = 0

    def register_ai_message(self):
        self._reset_ai_counter_if_new_day()
        self.ai_msgs_used += 1


class Employee(db.Model):
    """Funcionário de uma conta corporativa (registro simples, sem login próprio)."""
    __tablename__ = 'employees'
    id         = db.Column(db.Integer, primary_key=True)
    owner_id   = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    name       = db.Column(db.String(120), nullable=False)
    role       = db.Column(db.String(120), default='')
    color      = db.Column(db.String(20), default='#2563eb')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    tasks      = db.relationship('Task', backref='employee', lazy=True)

    def to_dict(self):
        all_t = self.tasks
        total = len(all_t)
        done  = sum(1 for t in all_t if t.status == 'concluido')
        return {
            'id': self.id, 'name': self.name, 'role': self.role or '', 'color': self.color,
            'total': total,
            'pendente': sum(1 for t in all_t if t.status == 'pendente'),
            'em_andamento': sum(1 for t in all_t if t.status == 'em_andamento'),
            'concluido': done,
            'pct': round((done / total) * 100) if total else 0,
        }


class Task(db.Model):
    __tablename__ = 'tasks'
    id          = db.Column(db.Integer, primary_key=True)
    user_id     = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True)
    name        = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, default='')
    priority    = db.Column(db.String(20), default='media')   # alta|media|baixa
    status      = db.Column(db.String(20), default='pendente') # pendente|em_andamento|concluido
    deadline    = db.Column(db.Date, nullable=True)
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at  = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id':           self.id,
            'name':         self.name,
            'description':  self.description or '',
            'priority':     self.priority,
            'status':       self.status,
            'deadline':     self.deadline.strftime('%Y-%m-%d') if self.deadline else None,
            'deadline_fmt': self.deadline.strftime('%d/%m/%Y') if self.deadline else None,
            'created_at':   self.created_at.isoformat(),
            'employee_id':  self.employee_id,
            'employee_name': self.employee.name if self.employee_id and self.employee else None,
        }


class Notification(db.Model):
    __tablename__ = 'notifications'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    ntype      = db.Column(db.String(30), default='info')  # task_created|task_updated|task_status|task_deleted
    title      = db.Column(db.String(160), nullable=False)
    message    = db.Column(db.String(300), default='')
    read       = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id, 'type': self.ntype, 'title': self.title,
            'message': self.message, 'read': self.read,
            'created_at': self.created_at.isoformat(),
        }


class Conversation(db.Model):
    __tablename__ = 'conversations'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    title      = db.Column(db.String(160), default='Nova conversa')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)
    messages   = db.relationship('ChatMessage', backref='conversation', lazy=True,
                                  cascade='all, delete-orphan', order_by='ChatMessage.created_at')

    def to_dict(self, with_messages=False):
        d = {'id': self.id, 'title': self.title,
             'created_at': self.created_at.isoformat(),
             'updated_at': self.updated_at.isoformat()}
        if with_messages:
            d['messages'] = [m.to_dict() for m in self.messages]
        return d


class ChatMessage(db.Model):
    __tablename__ = 'chat_messages'
    id              = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey('conversations.id', ondelete='CASCADE'), nullable=False)
    role            = db.Column(db.String(10), nullable=False)  # user | assistant
    content         = db.Column(db.Text, nullable=False)
    report_url      = db.Column(db.String(255), nullable=True)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id, 'role': self.role, 'content': self.content,
            'report_url': self.report_url, 'created_at': self.created_at.isoformat(),
        }

# ═══════════════════════════════ AUTH ═════════════════════════════════════════

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'user_id' not in session:
            if request.is_json:
                return jsonify({'error': 'Não autorizado'}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return wrapper

def current_user():
    return db.session.get(User, session['user_id'])

def corp_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        u = current_user()
        if not u or u.account_type != 'corporativo':
            if request.is_json:
                return jsonify({'success': False, 'error': 'Recurso exclusivo do plano Corporativo.',
                                 'upgrade_required': True, 'redirect': '/planos'}), 403
            return redirect(url_for('planos'))
        return f(*args, **kwargs)
    return wrapper

# ═══════════════════════════════ NOTIFICAÇÕES (helper) ═════════════════════════

def notify(user_id, ntype, title, message=''):
    n = Notification(user_id=user_id, ntype=ntype, title=title, message=message)
    db.session.add(n)
    # não faz commit aqui — quem chama já está numa transação de salvar a tarefa

# ═══════════════════════════════ IA — GROQ ══════════════════════════════════════

REPORT_KEYWORDS = ['docx', 'word', 'relatório', 'relatorio', 'documento', 'exportar',
                    'baixar relatório', 'baixar relatorio', 'gerar relatório', 'gerar relatorio']

def build_ai_context(user):
    all_t = Task.query.filter_by(user_id=user.id).all()
    pend  = sum(1 for t in all_t if t.status == 'pendente')
    prog  = sum(1 for t in all_t if t.status == 'em_andamento')
    done  = sum(1 for t in all_t if t.status == 'concluido')
    ctx = (f"Data e hora atuais: {data_extenso(agora_br())} (fuso de Brasília).\n"
           f"O usuário ({user.username}) tem conta do tipo '{user.account_type}'.\n"
           f"Tarefas do usuário: {len(all_t)} no total — {pend} pendentes, {prog} em andamento, {done} concluídas.")
    if all_t:
        nomes = [t.name for t in all_t[:6]]
        ctx += f" Exemplos de tarefas: {', '.join(nomes)}."

    if user.account_type == 'corporativo':
        emps = Employee.query.filter_by(owner_id=user.id).all()
        if emps:
            ctx += "\nEquipe (funcionários cadastrados pela conta corporativa):"
            for e in emps:
                d = e.to_dict()
                ctx += (f"\n- {e.name} ({e.role or 'sem cargo'}): {d['total']} tarefa(s), "
                        f"{d['pendente']} pendente(s), {d['em_andamento']} em andamento, "
                        f"{d['concluido']} concluída(s) ({d['pct']}%).")
        else:
            ctx += "\nAinda não há funcionários cadastrados na equipe."
    return ctx


def call_groq(system_prompt, history_msgs, user_message):
    if not GROQ_API_KEY or GROQ_API_KEY.startswith('coloque_aqui'):
        return None, ('⚠️ Chave da IA (Groq) não configurada. Peça uma chave gratuita em '
                       'console.groq.com/keys e coloque em GROQ_API_KEY no arquivo .env '
                       '(ou nas variáveis de ambiente do Render).')
    messages = [{'role': 'system', 'content': system_prompt}]
    for h in history_msgs[-10:]:
        role = 'assistant' if h.get('role') == 'assistant' else 'user'
        if h.get('content'):
            messages.append({'role': role, 'content': h['content']})
    messages.append({'role': 'user', 'content': user_message})

    body = {
        'model': GROQ_MODEL,
        'messages': messages,
        'temperature': 0.7,
        'max_tokens': 700,
    }
    try:
        resp = requests.post(GROQ_URL, headers={'Content-Type': 'application/json',
                                                  'Authorization': f'Bearer {GROQ_API_KEY}'},
                              json=body, timeout=30)
        if resp.status_code in (401, 403):
            return None, '⚠️ Chave da IA inválida ou sem permissão. Verifique GROQ_API_KEY.'
        if resp.status_code == 429:
            return None, '⚠️ Limite de uso gratuito da IA atingido no momento. Tente novamente em instantes.'
        resp.raise_for_status()
        data = resp.json()
        choices = data.get('choices') or []
        if not choices:
            return None, '⚠️ A IA não retornou uma resposta. Tente novamente.'
        text = (choices[0].get('message', {}).get('content') or '').strip()
        return (text or '(sem conteúdo)'), None
    except requests.exceptions.Timeout:
        return None, '⚠️ A IA demorou demais para responder. Tente novamente.'
    except Exception as e:
        return None, f'⚠️ Erro ao contatar a IA: {str(e)[:160]}'

# ═══════════════════════════════ RELATÓRIO DOCX ════════════════════════════════

def gerar_relatorio_docx(user, scope='me'):
    from docx import Document
    from docx.shared import Pt, Inches, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    doc = Document()
    style = doc.styles['Normal']
    style.font.name = 'Calibri'
    style.font.size = Pt(10.5)

    h = doc.add_heading('Relatório de Tarefas — TaskAI', level=0)
    sub = doc.add_paragraph(f'Gerado em {data_extenso(agora_br())} · Conta: {user.username} '
                             f'({"Corporativo" if user.account_type == "corporativo" else "Comum"})')
    sub.runs[0].font.size = Pt(10)
    sub.runs[0].font.color.rgb = RGBColor(0x55, 0x55, 0x55)

    def resumo(tasks, titulo):
        doc.add_heading(titulo, level=1)
        total = len(tasks)
        pend  = sum(1 for t in tasks if t.status == 'pendente')
        prog  = sum(1 for t in tasks if t.status == 'em_andamento')
        done  = sum(1 for t in tasks if t.status == 'concluido')
        pct   = round((done / total) * 100) if total else 0
        table = doc.add_table(rows=2, cols=4)
        table.style = 'Light Grid Accent 1'
        hdr = table.rows[0].cells
        for i, txt in enumerate(['Total', 'Pendentes', 'Em andamento', 'Concluídas']):
            hdr[i].text = txt
        vals = table.rows[1].cells
        for i, txt in enumerate([str(total), str(pend), str(prog), str(done)]):
            vals[i].text = txt
        doc.add_paragraph(f'Progresso geral: {pct}% concluído.')

    def tabela_tarefas(tasks, titulo, mostrar_func=False):
        doc.add_heading(titulo, level=2)
        if not tasks:
            doc.add_paragraph('Nenhuma tarefa cadastrada.')
            return
        cols = 5 + (1 if mostrar_func else 0)
        table = doc.add_table(rows=1, cols=cols)
        table.style = 'Light List Accent 1'
        headers = ['Tarefa', 'Prioridade', 'Status', 'Prazo']
        if mostrar_func:
            headers.append('Funcionário')
        headers.append('Descrição')
        for i, txt in enumerate(headers):
            table.rows[0].cells[i].text = txt
        pmap = {'alta': 'Alta', 'media': 'Média', 'baixa': 'Baixa'}
        smap = {'pendente': 'Pendente', 'em_andamento': 'Em andamento', 'concluido': 'Concluído'}
        for t in tasks:
            row = table.add_row().cells
            row[0].text = t.name
            row[1].text = pmap.get(t.priority, t.priority)
            row[2].text = smap.get(t.status, t.status)
            row[3].text = t.deadline.strftime('%d/%m/%Y') if t.deadline else '—'
            idx = 4
            if mostrar_func:
                row[idx].text = t.employee.name if t.employee_id and t.employee else '—'
                idx += 1
            row[idx].text = (t.description or '—')[:200]

    all_tasks = Task.query.filter_by(user_id=user.id).all()

    if scope == 'team' and user.account_type == 'corporativo':
        resumo(all_tasks, 'Resumo geral da equipe')
        emps = Employee.query.filter_by(owner_id=user.id).all()
        if emps:
            doc.add_heading('Progresso por funcionário', level=1)
            table = doc.add_table(rows=1, cols=5)
            table.style = 'Light Grid Accent 1'
            for i, txt in enumerate(['Funcionário', 'Total', 'Pendentes', 'Em andamento', 'Concluídas (%)']):
                table.rows[0].cells[i].text = txt
            for e in emps:
                d = e.to_dict()
                row = table.add_row().cells
                row[0].text = e.name + (f' — {e.role}' if e.role else '')
                row[1].text = str(d['total'])
                row[2].text = str(d['pendente'])
                row[3].text = str(d['em_andamento'])
                row[4].text = f"{d['concluido']} ({d['pct']}%)"
        doc.add_heading('Detalhamento de tarefas', level=1)
        tabela_tarefas(all_tasks, 'Todas as tarefas da equipe', mostrar_func=True)
    else:
        resumo(all_tasks, 'Resumo das suas tarefas')
        tabela_tarefas(all_tasks, 'Detalhamento das tarefas', mostrar_func=False)

    footer = doc.add_paragraph('Gerado automaticamente pelo assistente de IA do TaskAI.')
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    footer.runs[0].font.size = Pt(8)
    footer.runs[0].font.color.rgb = RGBColor(0x99, 0x99, 0x99)

    fname = f'relatorio_{scope}_{user.id}_{uuid.uuid4().hex[:8]}.docx'
    fpath = os.path.join(REPORT_DIR, fname)
    doc.save(fpath)
    return fname


def deve_gerar_relatorio(msg):
    m = msg.lower()
    return any(k in m for k in REPORT_KEYWORDS)

# ═══════════════════════════════ PAGES ════════════════════════════════════════

@app.route('/')
def index():
    return redirect(url_for('dashboard') if 'user_id' in session else url_for('login'))

@app.route('/login')
def login():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route('/dashboard')
@login_required
def dashboard():
    user      = current_user()
    all_tasks = Task.query.filter_by(user_id=user.id).all()
    recent    = Task.query.filter_by(user_id=user.id)\
                          .order_by(Task.created_at.desc()).limit(6).all()
    stats = {
        'total':        len(all_tasks),
        'pendente':     sum(1 for t in all_tasks if t.status == 'pendente'),
        'em_andamento': sum(1 for t in all_tasks if t.status == 'em_andamento'),
        'concluido':    sum(1 for t in all_tasks if t.status == 'concluido'),
    }
    employees = Employee.query.filter_by(owner_id=user.id).all() if user.account_type == 'corporativo' else []
    return render_template('dashboard.html', user=user, stats=stats, recent_tasks=recent, employees=employees)

@app.route('/tasks')
@login_required
def tasks():
    user      = current_user()
    search    = request.args.get('search', '')
    employees = Employee.query.filter_by(owner_id=user.id).all() if user.account_type == 'corporativo' else []
    return render_template('tasks.html', user=user, initial_search=search, employees=employees)

@app.route('/settings')
@login_required
def settings():
    user = current_user()
    return render_template('settings.html', user=user)

@app.route('/chat')
@login_required
def chat_page():
    user = current_user()
    return render_template('chat.html', user=user)

@app.route('/equipe')
@login_required
@corp_required
def equipe():
    user = current_user()
    employees = Employee.query.filter_by(owner_id=user.id).order_by(Employee.created_at.desc()).all()
    return render_template('equipe.html', user=user, employees=[e.to_dict() for e in employees],
                            free_limit=FREE_EMPLOYEE_LIMIT)

@app.route('/planos')
@login_required
def planos():
    user = current_user()
    return render_template('planos.html', user=user, ai_limit_comum=AI_LIMIT_COMUM,
                            ai_limit_corp=AI_LIMIT_CORP_FREE, free_employee_limit=FREE_EMPLOYEE_LIMIT)

# ═══════════════════════════════ AUTH API ═════════════════════════════════════

@app.route('/api/login', methods=['POST'])
def api_login():
    d    = request.get_json()
    user = User.query.filter_by(email=d.get('email', '').strip().lower()).first()
    if user and check_password_hash(user.password_hash, d.get('password', '')):
        session.permanent = True
        session['user_id']  = user.id
        session['username'] = user.username
        return jsonify({'success': True, 'redirect': '/dashboard'})
    return jsonify({'success': False, 'error': 'Email ou senha incorretos'}), 401

@app.route('/api/register', methods=['POST'])
def api_register():
    d        = request.get_json()
    username = d.get('username', '').strip()
    email    = d.get('email', '').strip().lower()
    password = d.get('password', '')
    acc_type = d.get('account_type', 'comum')
    if acc_type not in ('comum', 'corporativo'):
        acc_type = 'comum'

    if not username or not email or not password:
        return jsonify({'success': False, 'error': 'Todos os campos são obrigatórios'}), 400
    if len(username) < 2:
        return jsonify({'success': False, 'error': 'Nome deve ter pelo menos 2 caracteres'}), 400
    if len(password) < 6:
        return jsonify({'success': False, 'error': 'Senha deve ter pelo menos 6 caracteres'}), 400
    if User.query.filter_by(email=email).first():
        return jsonify({'success': False, 'error': 'Este email já está em uso'}), 400

    palette = ['#2563eb', '#7c3aed', '#0d9488', '#db2777', '#ea580c', '#16a34a']
    user = User(username=username, email=email,
                password_hash=generate_password_hash(password),
                account_type=acc_type,
                avatar_color=palette[hash(email) % len(palette)])
    db.session.add(user)
    db.session.commit()

    session.permanent  = True
    session['user_id'] = user.id
    session['username']= user.username
    return jsonify({'success': True, 'redirect': '/dashboard'})

# ═══════════════════════════════ TASKS API ════════════════════════════════════

@app.route('/api/tasks', methods=['GET'])
@login_required
def get_tasks():
    status = request.args.get('status', 'all')
    sort   = request.args.get('sort', 'newest')
    search = request.args.get('search', '').strip()

    q = Task.query.filter_by(user_id=session['user_id'])
    if status != 'all':
        q = q.filter_by(status=status)
    if search:
        q = q.filter(Task.name.ilike(f'%{search}%'))
    if sort == 'newest':
        q = q.order_by(Task.created_at.desc())
    elif sort == 'oldest':
        q = q.order_by(Task.created_at.asc())

    tasks_list = q.all()
    pmap = {'alta': 1, 'media': 2, 'baixa': 3}
    if sort == 'priority_high':
        tasks_list.sort(key=lambda t: pmap.get(t.priority, 4))
    elif sort == 'priority_low':
        tasks_list.sort(key=lambda t: pmap.get(t.priority, 4), reverse=True)

    all_t = Task.query.filter_by(user_id=session['user_id']).all()
    stats = {
        'total':        len(all_t),
        'pendente':     sum(1 for t in all_t if t.status == 'pendente'),
        'em_andamento': sum(1 for t in all_t if t.status == 'em_andamento'),
        'concluido':    sum(1 for t in all_t if t.status == 'concluido'),
    }
    return jsonify({'tasks': [t.to_dict() for t in tasks_list], 'stats': stats})


@app.route('/api/tasks/search')
@login_required
def search_tasks():
    q = request.args.get('q', '').strip()
    if len(q) < 1:
        return jsonify({'tasks': []})
    tasks = Task.query.filter(
        Task.user_id == session['user_id'],
        Task.name.ilike(f'%{q}%')
    ).limit(8).all()
    return jsonify({'tasks': [t.to_dict() for t in tasks]})


@app.route('/api/tasks', methods=['POST'])
@login_required
def create_task():
    d    = request.get_json()
    name = d.get('name', '').strip()
    if not name:
        return jsonify({'success': False, 'error': 'Nome da tarefa é obrigatório'}), 400

    deadline = None
    if d.get('deadline'):
        try:
            deadline = datetime.strptime(d['deadline'], '%Y-%m-%d').date()
        except Exception:
            pass

    user = current_user()
    employee_id = None
    if user.account_type == 'corporativo' and d.get('employee_id'):
        try:
            eid = int(d['employee_id'])
            if Employee.query.filter_by(id=eid, owner_id=user.id).first():
                employee_id = eid
        except (ValueError, TypeError):
            pass

    task = Task(
        user_id     = user.id,
        employee_id = employee_id,
        name        = name,
        description = d.get('description', '').strip(),
        priority    = d.get('priority', 'media'),
        status      = 'pendente',
        deadline    = deadline,
    )
    db.session.add(task)
    notify(user.id, 'task_created', 'Nova tarefa criada', f'"{name}" foi adicionada.')
    db.session.commit()
    return jsonify({'success': True, 'task': task.to_dict()})


@app.route('/api/tasks/<int:tid>', methods=['PUT'])
@login_required
def update_task(tid):
    task = Task.query.filter_by(id=tid, user_id=session['user_id']).first()
    if not task:
        return jsonify({'success': False, 'error': 'Tarefa não encontrada'}), 404
    d = request.get_json()
    user = current_user()

    status_changed = False
    if 'name'        in d and d['name'].strip(): task.name        = d['name'].strip()
    if 'description' in d:                       task.description = d['description'].strip()
    if 'priority'    in d:                       task.priority    = d['priority']
    if 'status'      in d and d['status'] != task.status:
        task.status = d['status']
        status_changed = True
    if 'deadline'    in d:
        task.deadline = None
        if d['deadline']:
            try: task.deadline = datetime.strptime(d['deadline'], '%Y-%m-%d').date()
            except Exception: pass
    if 'employee_id' in d and user.account_type == 'corporativo':
        if d['employee_id'] in (None, '', 'null'):
            task.employee_id = None
        else:
            try:
                eid = int(d['employee_id'])
                if Employee.query.filter_by(id=eid, owner_id=user.id).first():
                    task.employee_id = eid
            except (ValueError, TypeError):
                pass

    task.updated_at = datetime.utcnow()
    if status_changed:
        smap = {'pendente': 'Pendente', 'em_andamento': 'Em andamento', 'concluido': 'Concluído'}
        notify(user.id, 'task_status', 'Status de tarefa alterado',
               f'"{task.name}" agora está: {smap.get(task.status, task.status)}.')
    else:
        notify(user.id, 'task_updated', 'Tarefa atualizada', f'"{task.name}" foi editada.')
    db.session.commit()
    return jsonify({'success': True, 'task': task.to_dict()})


@app.route('/api/tasks/<int:tid>', methods=['DELETE'])
@login_required
def delete_task(tid):
    task = Task.query.filter_by(id=tid, user_id=session['user_id']).first()
    if not task:
        return jsonify({'success': False, 'error': 'Tarefa não encontrada'}), 404
    nome = task.name
    db.session.delete(task)
    notify(session['user_id'], 'task_deleted', 'Tarefa removida', f'"{nome}" foi excluída.')
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/tasks/bulk-delete', methods=['POST'])
@login_required
def bulk_delete():
    ids = request.get_json().get('ids', [])
    if ids:
        Task.query.filter(
            Task.id.in_(ids),
            Task.user_id == session['user_id']
        ).delete(synchronize_session=False)
        notify(session['user_id'], 'task_deleted', 'Tarefas removidas',
               f'{len(ids)} tarefa(s) excluída(s) em lote.')
        db.session.commit()
    return jsonify({'success': True})

# ═══════════════════════════════ FUNCIONÁRIOS (equipe) ═════════════════════════

@app.route('/api/employees', methods=['GET'])
@login_required
@corp_required
def list_employees():
    emps = Employee.query.filter_by(owner_id=session['user_id']).order_by(Employee.created_at.desc()).all()
    return jsonify({'employees': [e.to_dict() for e in emps]})


@app.route('/api/employees', methods=['POST'])
@login_required
@corp_required
def create_employee():
    user = current_user()
    existing = Employee.query.filter_by(owner_id=user.id).count()
    if user.plan != 'pro' and existing >= FREE_EMPLOYEE_LIMIT:
        return jsonify({'success': False, 'upgrade_required': True, 'redirect': '/planos',
                         'error': (f'O plano gratuito permite até {FREE_EMPLOYEE_LIMIT} funcionários. '
                                   'Ative o plano Pro para adicionar mais.')}), 402

    d = request.get_json()
    name = d.get('name', '').strip()
    if not name:
        return jsonify({'success': False, 'error': 'Nome do funcionário é obrigatório'}), 400
    palette = ['#2563eb', '#7c3aed', '#0d9488', '#db2777', '#ea580c', '#16a34a', '#0891b2']
    emp = Employee(owner_id=user.id, name=name, role=d.get('role', '').strip(),
                    color=palette[hash(name + str(uuid.uuid4())) % len(palette)])
    db.session.add(emp)
    db.session.commit()
    return jsonify({'success': True, 'employee': emp.to_dict()})


@app.route('/api/employees/<int:eid>', methods=['DELETE'])
@login_required
@corp_required
def delete_employee(eid):
    emp = Employee.query.filter_by(id=eid, owner_id=session['user_id']).first()
    if not emp:
        return jsonify({'success': False, 'error': 'Funcionário não encontrado'}), 404
    db.session.delete(emp)
    db.session.commit()
    return jsonify({'success': True})

# ═══════════════════════════════ RELATÓRIO API ═════════════════════════════════

@app.route('/api/report/docx')
@login_required
def download_report():
    user  = current_user()
    scope = request.args.get('scope', 'me')
    if scope == 'team' and user.account_type != 'corporativo':
        scope = 'me'
    fname = gerar_relatorio_docx(user, scope=scope)
    fpath = os.path.join(REPORT_DIR, fname)
    nice_name = 'relatorio_equipe.docx' if scope == 'team' else 'relatorio_tarefas.docx'
    return send_file(fpath, as_attachment=True, download_name=nice_name,
                      mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')

# ═══════════════════════════════ NOTIFICAÇÕES API ══════════════════════════════

@app.route('/api/notifications', methods=['GET'])
@login_required
def get_notifications():
    notifs = Notification.query.filter_by(user_id=session['user_id'])\
                                .order_by(Notification.created_at.desc()).limit(30).all()
    unread = Notification.query.filter_by(user_id=session['user_id'], read=False).count()
    return jsonify({'notifications': [n.to_dict() for n in notifs], 'unread': unread})


@app.route('/api/notifications/read', methods=['POST'])
@login_required
def mark_notifications_read():
    d = request.get_json() or {}
    nid = d.get('id')
    q = Notification.query.filter_by(user_id=session['user_id'])
    if nid:
        q = q.filter_by(id=nid)
    q.update({'read': True})
    db.session.commit()
    return jsonify({'success': True})

# ═══════════════════════════════ USER API ═════════════════════════════════════

@app.route('/api/user/update', methods=['PUT'])
@login_required
def update_user():
    d    = request.get_json()
    user = current_user()

    new_username = d.get('username', '').strip()
    new_email    = d.get('email', '').strip().lower()

    if new_username:
        user.username       = new_username
        session['username'] = new_username
    if new_email and new_email != user.email:
        if User.query.filter_by(email=new_email).first():
            return jsonify({'success': False, 'error': 'Email já em uso'}), 400
        user.email = new_email

    db.session.commit()
    return jsonify({'success': True, 'user': user.to_dict()})


@app.route('/api/user/password', methods=['PUT'])
@login_required
def change_password():
    d    = request.get_json()
    user = current_user()
    if not check_password_hash(user.password_hash, d.get('current_password', '')):
        return jsonify({'success': False, 'error': 'Senha atual incorreta'}), 400
    new_pw = d.get('new_password', '')
    if len(new_pw) < 6:
        return jsonify({'success': False,
                        'error': 'Nova senha deve ter pelo menos 6 caracteres'}), 400
    user.password_hash = generate_password_hash(new_pw)
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/user/delete', methods=['DELETE'])
@login_required
def delete_user():
    d    = request.get_json()
    user = current_user()
    if not check_password_hash(user.password_hash, d.get('password', '')):
        return jsonify({'success': False, 'error': 'Senha incorreta'}), 400
    if user.avatar_path:
        try: os.remove(os.path.join(AVATAR_DIR, user.avatar_path))
        except OSError: pass
    db.session.delete(user)
    db.session.commit()
    session.clear()
    return jsonify({'success': True})


@app.route('/api/user/theme', methods=['PUT'])
@login_required
def set_theme():
    d = request.get_json() or {}
    t = d.get('theme', 'dark')
    if t not in ('dark', 'light'):
        t = 'dark'
    user = current_user()
    user.theme = t
    db.session.commit()
    return jsonify({'success': True, 'theme': t})


@app.route('/api/user/avatar-color', methods=['PUT'])
@login_required
def set_avatar_color():
    d = request.get_json() or {}
    color = d.get('color', '').strip()
    import re
    if not re.match(r'^#[0-9a-fA-F]{6}$', color):
        return jsonify({'success': False, 'error': 'Cor inválida'}), 400
    user = current_user()
    user.avatar_color = color
    db.session.commit()
    return jsonify({'success': True, 'avatar_color': color})


@app.route('/api/user/avatar', methods=['POST'])
@login_required
def upload_avatar():
    if 'avatar' not in request.files:
        return jsonify({'success': False, 'error': 'Nenhum arquivo enviado'}), 400
    file = request.files['avatar']
    if file.filename == '':
        return jsonify({'success': False, 'error': 'Nenhum arquivo selecionado'}), 400
    ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
    if ext not in ALLOWED_AVATAR_EXT:
        return jsonify({'success': False, 'error': 'Formato inválido. Use PNG, JPG ou WEBP.'}), 400

    try:
        from PIL import Image, ImageOps
        img = Image.open(file.stream)
        img = ImageOps.exif_transpose(img)
        img = img.convert('RGB')
        w, h = img.size
        s = min(w, h)
        img = img.crop(((w - s) // 2, (h - s) // 2, (w + s) // 2, (h + s) // 2))
        img = img.resize((256, 256))
    except Exception:
        return jsonify({'success': False, 'error': 'Não foi possível processar a imagem.'}), 400

    user = current_user()
    if user.avatar_path:
        try: os.remove(os.path.join(AVATAR_DIR, user.avatar_path))
        except OSError: pass

    fname = f'user_{user.id}_{uuid.uuid4().hex[:10]}.jpg'
    img.save(os.path.join(AVATAR_DIR, fname), 'JPEG', quality=88)
    user.avatar_path = fname
    db.session.commit()
    return jsonify({'success': True, 'avatar_url': '/static/uploads/avatars/' + fname})


@app.route('/api/user/avatar', methods=['DELETE'])
@login_required
def remove_avatar():
    user = current_user()
    if user.avatar_path:
        try: os.remove(os.path.join(AVATAR_DIR, user.avatar_path))
        except OSError: pass
        user.avatar_path = None
        db.session.commit()
    return jsonify({'success': True})

# ═══════════════════════════════ PLANOS API ════════════════════════════════════

@app.route('/api/plans/upgrade', methods=['POST'])
@login_required
def upgrade_plan():
    """Ativação de demonstração — não processa pagamento real."""
    user = current_user()
    user.plan = 'pro'
    db.session.commit()
    return jsonify({'success': True, 'plan': 'pro'})


@app.route('/api/plans/downgrade', methods=['POST'])
@login_required
def downgrade_plan():
    user = current_user()
    user.plan = 'free'
    db.session.commit()
    return jsonify({'success': True, 'plan': 'free'})

# ═══════════════════════════════ CHAT / CONVERSAS API ══════════════════════════

def get_or_create_active_conversation(user_id):
    conv = Conversation.query.filter_by(user_id=user_id).order_by(Conversation.updated_at.desc()).first()
    if not conv:
        conv = Conversation(user_id=user_id, title='Nova conversa')
        db.session.add(conv)
        db.session.commit()
    return conv


@app.route('/api/chat/active', methods=['GET'])
@login_required
def chat_active():
    conv = get_or_create_active_conversation(session['user_id'])
    return jsonify({'conversation': conv.to_dict(with_messages=True)})


@app.route('/api/chat/conversations', methods=['GET'])
@login_required
def list_conversations():
    convs = Conversation.query.filter_by(user_id=session['user_id'])\
                               .order_by(Conversation.updated_at.desc()).all()
    return jsonify({'conversations': [c.to_dict() for c in convs]})


@app.route('/api/chat/conversations', methods=['POST'])
@login_required
def new_conversation():
    conv = Conversation(user_id=session['user_id'], title='Nova conversa')
    db.session.add(conv)
    db.session.commit()
    return jsonify({'success': True, 'conversation': conv.to_dict(with_messages=True)})


@app.route('/api/chat/conversations/<int:cid>', methods=['GET'])
@login_required
def get_conversation(cid):
    conv = Conversation.query.filter_by(id=cid, user_id=session['user_id']).first()
    if not conv:
        return jsonify({'error': 'Conversa não encontrada'}), 404
    return jsonify({'conversation': conv.to_dict(with_messages=True)})


@app.route('/api/chat/conversations/<int:cid>', methods=['DELETE'])
@login_required
def delete_conversation(cid):
    conv = Conversation.query.filter_by(id=cid, user_id=session['user_id']).first()
    if not conv:
        return jsonify({'success': False, 'error': 'Conversa não encontrada'}), 404
    db.session.delete(conv)
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/chat/conversations/<int:cid>/messages', methods=['POST'])
@login_required
def send_chat_message(cid):
    conv = Conversation.query.filter_by(id=cid, user_id=session['user_id']).first()
    if not conv:
        return jsonify({'success': False, 'error': 'Conversa não encontrada'}), 404

    d = request.get_json()
    message = (d.get('message') or '').strip()
    if not message:
        return jsonify({'success': False, 'error': 'Mensagem vazia'}), 400

    user = current_user()
    remaining = user.ai_remaining()
    if remaining is not None and remaining <= 0:
        return jsonify({
            'success': False, 'limit_reached': True, 'redirect': '/planos',
            'error': ('Você atingiu seu limite diário de mensagens gratuitas da IA. '
                      'Veja os planos para continuar sem limites.')
        }), 402

    history = [m.to_dict() for m in conv.messages]

    system = (
        "Você é o TaskAI, assistente de produtividade integrado ao gerenciador de tarefas TaskAI.\n"
        f"Contexto atual:\n{build_ai_context(user)}\n\n"
        "Diretrizes:\n"
        "- Responda sempre em português brasileiro, de forma amigável, clara e concisa (máximo 3 parágrafos)\n"
        "- Foco em produtividade, organização, gerenciamento de tarefas e da equipe (quando houver)\n"
        "- Se perguntarem a data ou hora, responda usando a data/hora informada no contexto acima\n"
        "- Não invente tarefas ou funcionários que não estão no contexto\n"
        "- Não crie tarefas diretamente — oriente o usuário a fazê-lo pela interface\n"
        "- Se o usuário pedir um relatório, documento ou arquivo docx/word, informe que o relatório foi "
        "gerado e está disponível para download logo abaixo da sua resposta\n"
        "- Seja motivacional e prático"
    )

    reply, err = call_groq(system, history, message)

    user_msg = ChatMessage(conversation_id=conv.id, role='user', content=message)
    db.session.add(user_msg)

    if err:
        db.session.commit()
        return jsonify({'success': False, 'error': err})

    report_url = None
    if deve_gerar_relatorio(message):
        scope = 'team' if user.account_type == 'corporativo' else 'me'
        try:
            fname = gerar_relatorio_docx(user, scope=scope)
            report_url = f'/api/report/docx?scope={scope}'
        except Exception:
            report_url = None

    ai_msg = ChatMessage(conversation_id=conv.id, role='assistant', content=reply, report_url=report_url)
    db.session.add(ai_msg)

    if conv.title == 'Nova conversa':
        conv.title = message[:48] + ('…' if len(message) > 48 else '')
    conv.updated_at = datetime.utcnow()

    user.register_ai_message()
    db.session.commit()

    return jsonify({
        'success': True, 'response': reply, 'report_url': report_url,
        'ai_remaining': user.ai_remaining(),
    })

# ═══════════════════════════════ INIT ═════════════════════════════════════════

with app.app_context():
    db.create_all()

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(debug=True, port=port, host='0.0.0.0')
