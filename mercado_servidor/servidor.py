# -*- coding: utf-8 -*-
"""
Sistema de Mercado — servidor
Só usa a biblioteca padrão do Python (3.9+): http.server + sqlite3.
Uso:  python servidor.py            (porta 8000)
      set PORTA=8080 && python servidor.py
"""
import hashlib
import math
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
DADOS = os.path.join(BASE, "dados")
DB = os.path.join(DADOS, "mercado.db")
BACKUPS = os.path.join(DADOS, "backups")
STATIC = os.path.join(BASE, "static")
PORTA = int(os.environ.get("PORTA", "8000"))
SESSAO_HORAS = 14
PAPEIS = {"caixa": 1, "gerente": 2, "admin": 3}
FORMAS = ("dinheiro", "pix", "debito", "credito", "fiado")

SCHEMA = """
CREATE TABLE IF NOT EXISTS usuarios(
  id INTEGER PRIMARY KEY, nome TEXT NOT NULL, login TEXT NOT NULL UNIQUE COLLATE NOCASE,
  senha TEXT NOT NULL, papel TEXT NOT NULL DEFAULT 'caixa', ativo INTEGER NOT NULL DEFAULT 1, criado TEXT);
CREATE TABLE IF NOT EXISTS sessoes(
  token TEXT PRIMARY KEY, usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE, expira TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS config(chave TEXT PRIMARY KEY, valor TEXT);
CREATE TABLE IF NOT EXISTS fornecedores(
  id INTEGER PRIMARY KEY, nome TEXT NOT NULL, cnpj TEXT DEFAULT '', tel TEXT DEFAULT '', email TEXT DEFAULT '', contato TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS produtos(
  id INTEGER PRIMARY KEY, cod TEXT NOT NULL UNIQUE, nome TEXT NOT NULL, cat TEXT DEFAULT 'Outros', un TEXT DEFAULT 'UN',
  custo REAL DEFAULT 0, preco REAL NOT NULL, estoque REAL DEFAULT 0, min REAL DEFAULT 0,
  forn_id INTEGER REFERENCES fornecedores(id) ON DELETE SET NULL, validade TEXT DEFAULT '', ativo INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS clientes(
  id INTEGER PRIMARY KEY, nome TEXT NOT NULL, cpf TEXT DEFAULT '', tel TEXT DEFAULT '', ender TEXT DEFAULT '',
  limite REAL DEFAULT 0, saldo REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS caixas(
  id INTEGER PRIMARY KEY, usuario_id INTEGER NOT NULL REFERENCES usuarios(id), terminal TEXT DEFAULT '',
  abertura REAL DEFAULT 0, ini TEXT NOT NULL, fim TEXT, esperado REAL, contado REAL, dif REAL, total REAL,
  status TEXT NOT NULL DEFAULT 'aberto');
CREATE TABLE IF NOT EXISTS caixa_movs(
  id INTEGER PRIMARY KEY, caixa_id INTEGER NOT NULL REFERENCES caixas(id), tipo TEXT NOT NULL, valor REAL NOT NULL,
  obs TEXT DEFAULT '', data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vendas(
  id INTEGER PRIMARY KEY, data TEXT NOT NULL, caixa_id INTEGER REFERENCES caixas(id),
  usuario_id INTEGER REFERENCES usuarios(id), cliente_id INTEGER REFERENCES clientes(id) ON DELETE SET NULL,
  sub REAL, descon REAL DEFAULT 0, total REAL, troco REAL DEFAULT 0, status TEXT DEFAULT 'ok',
  cancelada_em TEXT, cancelada_por INTEGER, motivo TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS venda_itens(
  id INTEGER PRIMARY KEY, venda_id INTEGER NOT NULL REFERENCES vendas(id), produto_id INTEGER,
  nome TEXT, un TEXT, cat TEXT, qtd REAL, preco REAL, custo REAL);
CREATE TABLE IF NOT EXISTS venda_pags(
  id INTEGER PRIMARY KEY, venda_id INTEGER NOT NULL REFERENCES vendas(id), forma TEXT, valor REAL);
CREATE TABLE IF NOT EXISTS movs(
  id INTEGER PRIMARY KEY, data TEXT NOT NULL, produto_id INTEGER, tipo TEXT, qtd REAL, obs TEXT DEFAULT '',
  custo REAL, usuario_id INTEGER);
CREATE TABLE IF NOT EXISTS recebimentos(
  id INTEGER PRIMARY KEY, data TEXT NOT NULL, cliente_id INTEGER REFERENCES clientes(id) ON DELETE SET NULL,
  valor REAL, forma TEXT, usuario_id INTEGER, caixa_id INTEGER);
CREATE INDEX IF NOT EXISTS ix_vendas_data ON vendas(data);
CREATE INDEX IF NOT EXISTS ix_vendas_caixa ON vendas(caixa_id);
CREATE INDEX IF NOT EXISTS ix_itens_venda ON venda_itens(venda_id);
CREATE INDEX IF NOT EXISTS ix_pags_venda ON venda_pags(venda_id);
CREATE INDEX IF NOT EXISTS ix_movs_data ON movs(data);
"""


# ---------------------------------------------------------------- utilidades
class Erro(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def agora():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def hoje():
    return datetime.now().strftime("%Y-%m-%d")


def r2(v):
    return round(float(v) + 1e-9, 2)


def linha(q, preco):
    """Total de um item em centavos, arredondado igual à tela (meio centavo para cima)."""
    return math.floor(float(q) * float(preco) * 100 + 0.5 + 1e-6) / 100


def r3(v):
    return round(float(v) + 1e-9, 3)


def num(v, campo="valor", minimo=None):
    try:
        if isinstance(v, str):
            v = v.strip()
            if "," in v:
                v = v.replace(".", "").replace(",", ".")
        n = float(v or 0)
    except (TypeError, ValueError):
        raise Erro(f"Valor inválido em {campo}")
    if n != n or n in (float("inf"), float("-inf")):
        raise Erro(f"Valor inválido em {campo}")
    if minimo is not None and n < minimo:
        raise Erro(f"{campo} não pode ser menor que {minimo}")
    return n


def txt(v, campo="campo", obrig=False, maxlen=200):
    v = ("" if v is None else str(v)).strip()[:maxlen]
    if obrig and not v:
        raise Erro(f"Preencha {campo}")
    return v


def data_ok(v):
    v = txt(v, maxlen=10)
    if v and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise Erro("Data inválida")
    return v


def hash_senha(senha, sal=None):
    sal = sal or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", senha.encode(), bytes.fromhex(sal), 200_000).hex()
    return f"{sal}${h}"


def confere_senha(senha, guardado):
    try:
        sal, _ = guardado.split("$", 1)
    except ValueError:
        return False
    return secrets.compare_digest(hash_senha(senha, sal), guardado)


def conectar():
    c = sqlite3.connect(DB, timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=15000")
    return c


class Tx:
    """BEGIN IMMEDIATE: um caixa por vez escreve; os outros esperam (milissegundos)."""

    def __init__(self, c):
        self.c = c

    def __enter__(self):
        self.c.execute("BEGIN IMMEDIATE")
        return self.c

    def __exit__(self, et, ev, tb):
        self.c.execute("COMMIT" if et is None else "ROLLBACK")


def linhas(cur):
    return [dict(r) for r in cur.fetchall()]


def uma(cur):
    r = cur.fetchone()
    return dict(r) if r else None


def iniciar_banco():
    os.makedirs(BACKUPS, exist_ok=True)
    c = conectar()
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)
    c.execute("DELETE FROM sessoes WHERE expira < ?", (agora(),))
    c.close()


def backup_automatico():
    """Uma cópia por dia em dados/backups, guarda as últimas 30."""
    while True:
        try:
            destino = os.path.join(BACKUPS, f"mercado-{hoje()}.db")
            if not os.path.exists(destino):
                src, dst = conectar(), sqlite3.connect(destino)
                src.backup(dst)
                dst.close()
                src.close()
                antigos = sorted(f for f in os.listdir(BACKUPS) if f.endswith(".db"))
                for f in antigos[:-30]:
                    os.remove(os.path.join(BACKUPS, f))
        except Exception as e:  # nunca derruba o servidor
            print("Falha no backup automático:", e)
        time.sleep(3600)


# ---------------------------------------------------------------- dados de exemplo
EXEMPLO_PRODUTOS = [
    ("Arroz Tipo 1 5kg", "Mercearia", "UN", 19.9, 27.9, 40, 10), ("Feijão Carioca 1kg", "Mercearia", "UN", 6.2, 8.99, 55, 15),
    ("Açúcar Refinado 1kg", "Mercearia", "UN", 3.4, 4.79, 60, 15), ("Café Torrado 500g", "Mercearia", "UN", 14.5, 19.9, 25, 10),
    ("Óleo de Soja 900ml", "Mercearia", "UN", 5.8, 7.99, 48, 12), ("Macarrão Espaguete 500g", "Mercearia", "UN", 3.1, 4.49, 70, 20),
    ("Farinha de Trigo 1kg", "Mercearia", "UN", 3.9, 5.49, 30, 10), ("Leite Integral 1L", "Laticínios", "UN", 4.2, 5.79, 96, 24),
    ("Queijo Mussarela", "Laticínios", "KG", 32, 44.9, 8.5, 3), ("Iogurte Morango 170g", "Laticínios", "UN", 1.9, 2.99, 4, 12),
    ("Manteiga 200g", "Laticínios", "UN", 8.5, 12.9, 18, 6), ("Pão Francês", "Padaria", "KG", 9, 14.9, 12, 5),
    ("Bolo de Fubá", "Padaria", "UN", 7, 12.9, 6, 3), ("Banana Prata", "Hortifruti", "KG", 3.2, 5.99, 25, 8),
    ("Tomate", "Hortifruti", "KG", 4.5, 7.99, 3.2, 6), ("Batata", "Hortifruti", "KG", 3, 4.99, 30, 10),
    ("Maçã Gala", "Hortifruti", "KG", 6.5, 9.99, 18, 6), ("Alface Crespa", "Hortifruti", "UN", 1.5, 2.99, 15, 8),
    ("Peito de Frango", "Açougue", "KG", 13, 19.9, 20, 8), ("Carne Moída", "Açougue", "KG", 28, 39.9, 12, 5),
    ("Linguiça Toscana", "Açougue", "KG", 16, 24.9, 9, 4), ("Refrigerante Cola 2L", "Bebidas", "UN", 6.5, 9.99, 36, 12),
    ("Água Mineral 1,5L", "Bebidas", "UN", 1.2, 2.49, 80, 24), ("Cerveja Lata 350ml", "Bebidas", "UN", 2.8, 4.29, 120, 48),
    ("Suco de Uva 1L", "Bebidas", "UN", 6, 9.49, 14, 6), ("Detergente 500ml", "Limpeza", "UN", 1.7, 2.69, 45, 12),
    ("Sabão em Pó 1kg", "Limpeza", "UN", 9.5, 14.9, 20, 8), ("Água Sanitária 2L", "Limpeza", "UN", 3.5, 5.49, 2, 8),
    ("Papel Higiênico 12 rolos", "Higiene", "UN", 13, 19.9, 22, 8), ("Creme Dental 90g", "Higiene", "UN", 2.6, 4.49, 40, 12),
    ("Sabonete 85g", "Higiene", "UN", 1.3, 2.29, 60, 20), ("Shampoo 350ml", "Higiene", "UN", 8, 13.9, 15, 6),
]


def carregar_exemplo(c, uid):
    fs = {}
    for nome, cats in [("Distribuidora Central de Alimentos", "Mercearia Limpeza Higiene Padaria Açougue"),
                       ("Laticínios Vale Verde", "Laticínios"), ("Hortifruti Bom Campo", "Hortifruti"),
                       ("Bebidas Rio Claro", "Bebidas")]:
        fid = c.execute("INSERT INTO fornecedores(nome) VALUES(?)", (nome,)).lastrowid
        for cat in cats.split():
            fs[cat] = fid
    for i, (nome, cat, un, custo, preco, est, mn) in enumerate(EXEMPLO_PRODUTOS):
        cod = str(100 + i) if un == "KG" else "789" + str(1000000000 + i * 7919)[:10]
        pid = c.execute("INSERT INTO produtos(cod,nome,cat,un,custo,preco,estoque,min,forn_id) VALUES(?,?,?,?,?,?,?,?,?)",
                        (cod, nome, cat, un, custo, preco, est, mn, fs.get(cat))).lastrowid
        c.execute("INSERT INTO movs(data,produto_id,tipo,qtd,obs,custo,usuario_id) VALUES(?,?,?,?,?,?,?)",
                  (agora(), pid, "entrada", est, "Estoque inicial (exemplo)", custo, uid))
    for nome, tel, lim in [("Ana Paula Ribeiro", "(11) 97777-1111", 300), ("Carlos Mendes", "(11) 96666-2222", 200),
                           ("Juliana Costa", "(11) 95555-3333", 0), ("Roberto Alves", "(11) 94444-4444", 500)]:
        c.execute("INSERT INTO clientes(nome,tel,limite) VALUES(?,?,?)", (nome, tel, lim))


# ---------------------------------------------------------------- API
ROTAS = []


def rota(metodo, padrao, papel=None):
    def deco(f):
        ROTAS.append((metodo, re.compile("^" + padrao + "$"), papel, f))
        return f
    return deco


def get_config(c):
    cfg = {"nome": "Mercado", "cnpj": "", "ender": "", "tel": "", "rodape": "Obrigado pela preferência!", "desc_max_caixa": "10"}
    for r in c.execute("SELECT chave, valor FROM config"):
        cfg[r["chave"]] = r["valor"]
    return cfg


def pub_usuario(u):
    return u and {k: u[k] for k in ("id", "nome", "login", "papel")}


@rota("GET", "/api/estado")
def r_estado(x):
    tem = x.c.execute("SELECT COUNT(*) FROM usuarios").fetchone()[0]
    return {"setup": tem == 0, "usuario": pub_usuario(x.u), "config": get_config(x.c) if x.u else {"nome": get_config(x.c)["nome"]}}


@rota("POST", "/api/setup")
def r_setup(x):
    b = x.body
    nome, login, senha = txt(b.get("nome"), "nome", True), txt(b.get("login"), "login", True, 40), str(b.get("senha") or "")
    if len(senha) < 6:
        raise Erro("A senha precisa ter pelo menos 6 caracteres")
    with Tx(x.c) as c:
        if c.execute("SELECT COUNT(*) FROM usuarios").fetchone()[0]:
            raise Erro("O sistema já foi configurado", 403)
        uid = c.execute("INSERT INTO usuarios(nome,login,senha,papel,criado) VALUES(?,?,?,?,?)",
                        (nome, login, hash_senha(senha), "admin", agora())).lastrowid
        loja = txt(b.get("loja"), maxlen=80)
        if loja:
            c.execute("INSERT OR REPLACE INTO config VALUES('nome',?)", (loja,))
        if b.get("exemplo"):
            carregar_exemplo(c, uid)
    return x.cria_sessao(uid)


@rota("POST", "/api/login")
def r_login(x):
    login, senha = txt(x.body.get("login"), maxlen=40), str(x.body.get("senha") or "")
    u = uma(x.c.execute("SELECT * FROM usuarios WHERE login=? AND ativo=1", (login,)))
    if not u or not confere_senha(senha, u["senha"]):
        time.sleep(0.7)
        raise Erro("Usuário ou senha incorretos", 401)
    return x.cria_sessao(u["id"])


@rota("POST", "/api/logout")
def r_logout(x):
    if x.token:
        x.c.execute("DELETE FROM sessoes WHERE token=?", (x.token,))
    x.cookie = "sid=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
    return {"ok": True}


@rota("POST", "/api/minha-senha", "caixa")
def r_minha_senha(x):
    atual, nova = str(x.body.get("atual") or ""), str(x.body.get("nova") or "")
    u = uma(x.c.execute("SELECT senha FROM usuarios WHERE id=?", (x.u["id"],)))
    if not confere_senha(atual, u["senha"]):
        raise Erro("Senha atual incorreta")
    if len(nova) < 6:
        raise Erro("A nova senha precisa ter pelo menos 6 caracteres")
    x.c.execute("UPDATE usuarios SET senha=? WHERE id=?", (hash_senha(nova), x.u["id"]))
    x.c.execute("DELETE FROM sessoes WHERE usuario_id=? AND token<>?", (x.u["id"], x.token))
    return {"ok": True}


# --- configuração e usuários
@rota("PUT", "/api/config", "admin")
def r_config(x):
    with Tx(x.c) as c:
        for k in ("nome", "cnpj", "ender", "tel", "rodape", "desc_max_caixa"):
            if k in x.body:
                v = txt(x.body[k], k, k == "nome")
                if k == "desc_max_caixa":
                    v = str(num(v, "desconto máximo", 0))
                c.execute("INSERT OR REPLACE INTO config VALUES(?,?)", (k, v))
    return get_config(x.c)


@rota("GET", "/api/usuarios", "admin")
def r_usuarios(x):
    return linhas(x.c.execute("SELECT id,nome,login,papel,ativo,criado FROM usuarios ORDER BY nome"))


@rota("POST", "/api/usuarios", "admin")
@rota("PUT", r"/api/usuarios/(\d+)", "admin")
def r_usuario_salvar(x):
    b, uid = x.body, (int(x.m[0]) if x.m else None)
    nome, login = txt(b.get("nome"), "nome", True), txt(b.get("login"), "login", True, 40)
    papel = b.get("papel") if b.get("papel") in PAPEIS else "caixa"
    ativo = 1 if b.get("ativo", True) else 0
    senha = str(b.get("senha") or "")
    if (not uid or senha) and len(senha) < 6:
        raise Erro("A senha precisa ter pelo menos 6 caracteres")
    with Tx(x.c) as c:
        if uid:
            if uid == x.u["id"] and (papel != "admin" or not ativo):
                raise Erro("Você não pode tirar o seu próprio acesso de administrador")
            c.execute("UPDATE usuarios SET nome=?,login=?,papel=?,ativo=? WHERE id=?", (nome, login, papel, ativo, uid))
            if senha:
                c.execute("UPDATE usuarios SET senha=? WHERE id=?", (hash_senha(senha), uid))
            if senha or not ativo:
                c.execute("DELETE FROM sessoes WHERE usuario_id=?", (uid,))
        else:
            uid = c.execute("INSERT INTO usuarios(nome,login,senha,papel,ativo,criado) VALUES(?,?,?,?,?,?)",
                            (nome, login, hash_senha(senha), papel, ativo, agora())).lastrowid
    return {"id": uid}


# --- produtos e estoque
@rota("GET", "/api/produtos", "caixa")
def r_produtos(x):
    return linhas(x.c.execute("SELECT p.*, f.nome AS forn_nome FROM produtos p LEFT JOIN fornecedores f ON f.id=p.forn_id ORDER BY p.nome"))


def mov(c, pid, tipo, qtd, obs, uid, custo=None):
    c.execute("INSERT INTO movs(data,produto_id,tipo,qtd,obs,custo,usuario_id) VALUES(?,?,?,?,?,?,?)",
              (agora(), pid, tipo, qtd, obs, custo, uid))


@rota("POST", "/api/produtos", "gerente")
@rota("PUT", r"/api/produtos/(\d+)", "gerente")
def r_produto_salvar(x):
    b, pid = x.body, (int(x.m[0]) if x.m else None)
    d = dict(cod=txt(b.get("cod"), "código", True, 40), nome=txt(b.get("nome"), "nome", True),
             cat=txt(b.get("cat"), maxlen=40) or "Outros", un="KG" if b.get("un") == "KG" else "UN",
             custo=r2(num(b.get("custo"), "custo", 0)), preco=r2(num(b.get("preco"), "preço", 0)),
             min=r3(num(b.get("min"), "estoque mínimo", 0)), forn_id=int(b["forn_id"]) if str(b.get("forn_id") or "").isdigit() else None,
             validade=data_ok(b.get("validade")), ativo=0 if b.get("ativo") is False else 1)
    if d["preco"] <= 0:
        raise Erro("Informe o preço de venda")
    with Tx(x.c) as c:
        if c.execute("SELECT 1 FROM produtos WHERE cod=? AND id IS NOT ?", (d["cod"], pid)).fetchone():
            raise Erro("Já existe um produto com esse código")
        if pid:
            c.execute("UPDATE produtos SET cod=:cod,nome=:nome,cat=:cat,un=:un,custo=:custo,preco=:preco,min=:min,"
                      "forn_id=:forn_id,validade=:validade,ativo=:ativo WHERE id=:id", {**d, "id": pid})
        else:
            est = r3(num(b.get("estoque"), "estoque", 0))
            pid = c.execute("INSERT INTO produtos(cod,nome,cat,un,custo,preco,estoque,min,forn_id,validade,ativo) "
                            "VALUES(:cod,:nome,:cat,:un,:custo,:preco,:est,:min,:forn_id,:validade,:ativo)", {**d, "est": est}).lastrowid
            if est:
                mov(c, pid, "entrada", est, "Estoque inicial", x.u["id"], d["custo"])
    return {"id": pid}


@rota("POST", "/api/estoque/entrada", "gerente")
def r_entrada(x):
    b = x.body
    pid, q = int(num(b.get("pid"), "produto")), r3(num(b.get("qtd"), "quantidade"))
    if q <= 0:
        raise Erro("Quantidade deve ser maior que zero")
    with Tx(x.c) as c:
        p = uma(c.execute("SELECT * FROM produtos WHERE id=?", (pid,)))
        if not p:
            raise Erro("Produto não encontrado", 404)
        custo = r2(num(b.get("custo"), "custo", 0)) if str(b.get("custo") or "").strip() else p["custo"]
        est = max(0, p["estoque"])
        medio = r2((est * p["custo"] + q * custo) / (est + q)) if est + q else custo
        fid = int(b["forn_id"]) if str(b.get("forn_id") or "").isdigit() else p["forn_id"]
        val = data_ok(b.get("validade")) or p["validade"]
        c.execute("UPDATE produtos SET estoque=round(estoque+?,3), custo=?, forn_id=?, validade=? WHERE id=?", (q, medio, fid, val, pid))
        nf = txt(b.get("nf"), maxlen=40)
        mov(c, pid, "entrada", q, ("NF " + nf) if nf else "", x.u["id"], custo)
    return {"ok": True}


@rota("POST", "/api/estoque/ajuste", "gerente")
def r_ajuste(x):
    b = x.body
    pid, tipo, q = int(num(b.get("pid"), "produto")), b.get("tipo"), r3(num(b.get("qtd"), "quantidade", 0))
    if tipo not in ("perda", "ajuste"):
        raise Erro("Tipo inválido")
    with Tx(x.c) as c:
        p = uma(c.execute("SELECT * FROM produtos WHERE id=?", (pid,)))
        if not p:
            raise Erro("Produto não encontrado", 404)
        dq = -q if tipo == "perda" else r3(q - p["estoque"])
        if dq:
            c.execute("UPDATE produtos SET estoque=round(estoque+?,3) WHERE id=?", (dq, pid))
            mov(c, pid, tipo, dq, txt(b.get("obs")), x.u["id"])
    return {"ok": True}


@rota("GET", "/api/movs", "gerente")
def r_movs(x):
    return linhas(x.c.execute("SELECT m.*, p.nome AS produto, u.nome AS usuario FROM movs m LEFT JOIN produtos p ON p.id=m.produto_id "
                              "LEFT JOIN usuarios u ON u.id=m.usuario_id ORDER BY m.id DESC LIMIT 200"))


# --- clientes e fornecedores
@rota("GET", "/api/clientes", "caixa")
def r_clientes(x):
    return linhas(x.c.execute("SELECT c.*, (SELECT COUNT(*) FROM vendas v WHERE v.cliente_id=c.id AND v.status='ok') AS compras, "
                              "(SELECT COALESCE(SUM(total),0) FROM vendas v WHERE v.cliente_id=c.id AND v.status='ok') AS gasto "
                              "FROM clientes c ORDER BY c.nome"))


@rota("POST", "/api/clientes", "caixa")
@rota("PUT", r"/api/clientes/(\d+)", "gerente")
def r_cliente_salvar(x):
    b, cid = x.body, (int(x.m[0]) if x.m else None)
    d = (txt(b.get("nome"), "nome", True), txt(b.get("cpf"), maxlen=20), txt(b.get("tel"), maxlen=30), txt(b.get("ender")))
    # caixa pode cadastrar cliente, mas só gerente define limite de fiado
    lim = r2(num(b.get("limite"), "limite", 0)) if PAPEIS[x.u["papel"]] >= 2 else 0
    if cid:
        x.c.execute("UPDATE clientes SET nome=?,cpf=?,tel=?,ender=?,limite=? WHERE id=?", (*d, lim, cid))
    else:
        cid = x.c.execute("INSERT INTO clientes(nome,cpf,tel,ender,limite) VALUES(?,?,?,?,?)", (*d, lim)).lastrowid
    return {"id": cid}


@rota("DELETE", r"/api/clientes/(\d+)", "gerente")
def r_cliente_excluir(x):
    with Tx(x.c) as c:
        cl = uma(c.execute("SELECT saldo FROM clientes WHERE id=?", (int(x.m[0]),)))
        if cl and cl["saldo"] > 0.004:
            raise Erro("Cliente tem saldo devedor")
        c.execute("DELETE FROM clientes WHERE id=?", (int(x.m[0]),))
    return {"ok": True}


@rota("POST", r"/api/clientes/(\d+)/receber", "caixa")
def r_receber(x):
    forma = x.body.get("forma")
    if forma not in FORMAS or forma == "fiado":
        raise Erro("Forma de pagamento inválida")
    with Tx(x.c) as c:
        cl = uma(c.execute("SELECT * FROM clientes WHERE id=?", (int(x.m[0]),)))
        if not cl:
            raise Erro("Cliente não encontrado", 404)
        v = min(r2(num(x.body.get("valor"), "valor", 0)), r2(cl["saldo"]))
        if v <= 0:
            raise Erro("Nada a receber")
        cx = uma(c.execute("SELECT id FROM caixas WHERE usuario_id=? AND status='aberto'", (x.u["id"],)))
        if forma == "dinheiro" and not cx:
            raise Erro("Abra o seu caixa para receber em dinheiro")
        c.execute("UPDATE clientes SET saldo=round(saldo-?,2) WHERE id=?", (v, cl["id"]))
        c.execute("INSERT INTO recebimentos(data,cliente_id,valor,forma,usuario_id,caixa_id) VALUES(?,?,?,?,?,?)",
                  (agora(), cl["id"], v, forma, x.u["id"], cx and cx["id"]))
        if forma == "dinheiro":
            c.execute("INSERT INTO caixa_movs(caixa_id,tipo,valor,obs,data) VALUES(?,?,?,?,?)", (cx["id"], "receb", v, cl["nome"], agora()))
    return {"valor": v}


@rota("GET", "/api/fornecedores", "caixa")
def r_fornecedores(x):
    return linhas(x.c.execute("SELECT f.*, (SELECT COUNT(*) FROM produtos p WHERE p.forn_id=f.id AND p.ativo=1) AS produtos FROM fornecedores f ORDER BY nome"))


@rota("POST", "/api/fornecedores", "gerente")
@rota("PUT", r"/api/fornecedores/(\d+)", "gerente")
def r_forn_salvar(x):
    b, fid = x.body, (int(x.m[0]) if x.m else None)
    d = (txt(b.get("nome"), "nome", True), txt(b.get("cnpj"), maxlen=20), txt(b.get("tel"), maxlen=30), txt(b.get("email")), txt(b.get("contato")))
    if fid:
        x.c.execute("UPDATE fornecedores SET nome=?,cnpj=?,tel=?,email=?,contato=? WHERE id=?", (*d, fid))
    else:
        fid = x.c.execute("INSERT INTO fornecedores(nome,cnpj,tel,email,contato) VALUES(?,?,?,?,?)", d).lastrowid
    return {"id": fid}


@rota("DELETE", r"/api/fornecedores/(\d+)", "gerente")
def r_forn_excluir(x):
    x.c.execute("DELETE FROM fornecedores WHERE id=?", (int(x.m[0]),))
    return {"ok": True}


# --- caixa
def resumo_caixa(c, cx):
    pf = {f: 0.0 for f in FORMAS}
    for r in c.execute("SELECT p.forma, SUM(p.valor) s FROM venda_pags p JOIN vendas v ON v.id=p.venda_id "
                       "WHERE v.caixa_id=? AND v.status='ok' GROUP BY p.forma", (cx["id"],)):
        pf[r["forma"]] = r2(r["s"])
    t = c.execute("SELECT COUNT(*) n, COALESCE(SUM(total),0) tot, COALESCE(SUM(troco),0) troco FROM vendas WHERE caixa_id=? AND status='ok'",
                  (cx["id"],)).fetchone()
    pf["dinheiro"] = r2(pf["dinheiro"] - t["troco"])
    ms = {r["tipo"]: r["s"] for r in c.execute("SELECT tipo, SUM(valor) s FROM caixa_movs WHERE caixa_id=? GROUP BY tipo", (cx["id"],))}
    sg, sp, rc = r2(ms.get("sangria", 0)), r2(ms.get("suprimento", 0)), r2(ms.get("receb", 0))
    return {"n": t["n"], "tot": r2(t["tot"]), "pf": pf, "sangria": sg, "suprimento": sp, "receb": rc,
            "esperado": r2(cx["abertura"] + pf["dinheiro"] + sp + rc - sg)}


def meu_caixa(c, uid):
    return uma(c.execute("SELECT * FROM caixas WHERE usuario_id=? AND status='aberto'", (uid,)))


@rota("GET", "/api/caixa", "caixa")
def r_caixa(x):
    cx = meu_caixa(x.c, x.u["id"])
    return {"caixa": cx, "resumo": resumo_caixa(x.c, cx) if cx else None}


@rota("POST", "/api/caixa/abrir", "caixa")
def r_caixa_abrir(x):
    with Tx(x.c) as c:
        if meu_caixa(c, x.u["id"]):
            raise Erro("Você já tem um caixa aberto")
        term = txt(x.body.get("terminal"), maxlen=40)
        if term and c.execute("SELECT 1 FROM caixas WHERE status='aberto' AND terminal=? COLLATE NOCASE", (term,)).fetchone():
            raise Erro(f"O terminal {term} já está aberto por outro operador")
        c.execute("INSERT INTO caixas(usuario_id,terminal,abertura,ini) VALUES(?,?,?,?)",
                  (x.u["id"], term, r2(num(x.body.get("abertura"), "fundo de troco", 0)), agora()))
    return r_caixa(x)


@rota("POST", "/api/caixa/mov", "caixa")
def r_caixa_mov(x):
    tipo = x.body.get("tipo")
    if tipo not in ("sangria", "suprimento"):
        raise Erro("Tipo inválido")
    v = r2(num(x.body.get("valor"), "valor", 0))
    if v <= 0:
        raise Erro("Informe o valor")
    with Tx(x.c) as c:
        cx = meu_caixa(c, x.u["id"])
        if not cx:
            raise Erro("Seu caixa está fechado")
        if tipo == "sangria" and v > resumo_caixa(c, cx)["esperado"] + 0.004:
            raise Erro("Sangria maior que o dinheiro na gaveta")
        c.execute("INSERT INTO caixa_movs(caixa_id,tipo,valor,obs,data) VALUES(?,?,?,?,?)", (cx["id"], tipo, v, txt(x.body.get("obs")), agora()))
    return {"ok": True}


@rota("POST", "/api/caixa/fechar", "caixa")
def r_caixa_fechar(x):
    contado = r2(num(x.body.get("contado"), "valor contado", 0))
    with Tx(x.c) as c:
        cx = meu_caixa(c, x.u["id"])
        if not cx:
            raise Erro("Seu caixa já está fechado")
        r = resumo_caixa(c, cx)
        c.execute("UPDATE caixas SET status='fechado', fim=?, esperado=?, contado=?, dif=?, total=? WHERE id=?",
                  (agora(), r["esperado"], contado, r2(contado - r["esperado"]), r["tot"], cx["id"]))
    return {"esperado": r["esperado"], "contado": contado, "dif": r2(contado - r["esperado"])}


@rota("GET", "/api/caixas", "gerente")
def r_caixas(x):
    de, ate = x.q.get("de", "0000"), x.q.get("ate", "9999") + " 99"
    abertos = []
    for cx in linhas(x.c.execute("SELECT c.*, u.nome AS operador FROM caixas c JOIN usuarios u ON u.id=c.usuario_id WHERE status='aberto' ORDER BY ini")):
        cx["resumo"] = resumo_caixa(x.c, cx)
        abertos.append(cx)
    fechados = linhas(x.c.execute("SELECT c.*, u.nome AS operador FROM caixas c JOIN usuarios u ON u.id=c.usuario_id "
                                  "WHERE status='fechado' AND fim BETWEEN ? AND ? ORDER BY fim DESC LIMIT 300", (de, ate)))
    return {"abertos": abertos, "fechados": fechados}


# --- vendas
@rota("POST", "/api/vendas", "caixa")
def r_venda(x):
    b = x.body
    itens_in = b.get("itens") or []
    if not isinstance(itens_in, list) or not itens_in:
        raise Erro("Venda sem itens")
    pags_in = b.get("pags") or []
    with Tx(x.c) as c:
        cx = meu_caixa(c, x.u["id"])
        if not cx:
            raise Erro("Seu caixa está fechado. Abra o caixa para vender.")
        itens, sub = [], 0.0
        for it in itens_in:
            p = uma(c.execute("SELECT * FROM produtos WHERE id=?", (int(num(it.get("pid"), "produto")),)))
            if not p or not p["ativo"]:
                raise Erro("Produto não encontrado ou desativado")
            q = r3(num(it.get("qtd"), "quantidade"))
            if q <= 0:
                raise Erro(f"Quantidade inválida para {p['nome']}")
            if p["un"] == "UN" and q != int(q):
                raise Erro(f"{p['nome']} é vendido por unidade")
            if it.get("preco") is not None and abs(num(it["preco"]) - p["preco"]) > 0.004:
                raise Erro(f"O preço de {p['nome']} mudou para R$ {p['preco']:.2f}. Atualize a venda.".replace(".", ","), 409)
            itens.append((p, q))
            sub += linha(q, p["preco"])
        sub = r2(sub)
        desc = r2(num(b.get("desc"), "desconto", 0))
        if desc > sub:
            raise Erro("Desconto maior que o subtotal")
        if PAPEIS[x.u["papel"]] < 2:
            lim = num(get_config(c).get("desc_max_caixa", "10"))
            if sub and desc / sub * 100 > lim + 0.001:
                raise Erro(f"Desconto acima de {lim:g}% precisa de um gerente")
        total = r2(sub - desc)
        pags, pago, din = [], 0.0, 0.0
        for pg in pags_in:
            f, v = pg.get("forma"), r2(num(pg.get("valor"), "pagamento", 0))
            if f not in FORMAS:
                raise Erro("Forma de pagamento inválida")
            if v > 0:
                pags.append((f, v))
                pago += v
                din += v if f == "dinheiro" else 0
        pago = r2(pago)
        if pago < total:
            raise Erro("Pagamento menor que o total")
        troco = r2(pago - total)
        if troco > din + 0.004:
            raise Erro("Troco só é possível com pagamento em dinheiro")
        cli_id = int(b["cliente_id"]) if str(b.get("cliente_id") or "").isdigit() else None
        fiado = r2(sum(v for f, v in pags if f == "fiado"))
        if fiado:
            cl = cli_id and uma(c.execute("SELECT * FROM clientes WHERE id=?", (cli_id,)))
            if not cl:
                raise Erro("Escolha o cliente para vender no fiado")
            if not cl["limite"] or cl["saldo"] + fiado > cl["limite"] + 0.004:
                raise Erro(f"Limite de fiado excedido (disponível R$ {max(0, cl['limite'] - cl['saldo']):.2f})".replace(".", ","))
            c.execute("UPDATE clientes SET saldo=round(saldo+?,2) WHERE id=?", (fiado, cli_id))
        vid = c.execute("INSERT INTO vendas(data,caixa_id,usuario_id,cliente_id,sub,descon,total,troco) VALUES(?,?,?,?,?,?,?,?)",
                        (agora(), cx["id"], x.u["id"], cli_id, sub, desc, total, troco)).lastrowid
        for p, q in itens:
            c.execute("INSERT INTO venda_itens(venda_id,produto_id,nome,un,cat,qtd,preco,custo) VALUES(?,?,?,?,?,?,?,?)",
                      (vid, p["id"], p["nome"], p["un"], p["cat"], q, p["preco"], p["custo"]))
            c.execute("UPDATE produtos SET estoque=round(estoque-?,3) WHERE id=?", (q, p["id"]))
            mov(c, p["id"], "venda", -q, f"Venda nº {vid}", x.u["id"])
        for f, v in pags:
            c.execute("INSERT INTO venda_pags(venda_id,forma,valor) VALUES(?,?,?)", (vid, f, v))
    return venda_completa(x.c, vid)


def venda_completa(c, vid):
    v = uma(c.execute("SELECT v.*, u.nome AS operador, cl.nome AS cliente, cx.terminal FROM vendas v LEFT JOIN usuarios u ON u.id=v.usuario_id "
                      "LEFT JOIN clientes cl ON cl.id=v.cliente_id LEFT JOIN caixas cx ON cx.id=v.caixa_id WHERE v.id=?", (vid,)))
    if not v:
        raise Erro("Venda não encontrada", 404)
    v["itens"] = linhas(c.execute("SELECT * FROM venda_itens WHERE venda_id=? ORDER BY id", (vid,)))
    v["pags"] = linhas(c.execute("SELECT forma, valor FROM venda_pags WHERE venda_id=? ORDER BY id", (vid,)))
    return v


@rota("GET", "/api/vendas", "caixa")
def r_vendas(x):
    sql = ("SELECT v.id, v.data, v.total, v.status, v.troco, u.nome AS operador, cl.nome AS cliente, cx.terminal, "
           "(SELECT COUNT(*) FROM venda_itens i WHERE i.venda_id=v.id) AS nitens, "
           "(SELECT GROUP_CONCAT(forma, '+') FROM venda_pags p WHERE p.venda_id=v.id) AS formas "
           "FROM vendas v LEFT JOIN usuarios u ON u.id=v.usuario_id LEFT JOIN clientes cl ON cl.id=v.cliente_id "
           "LEFT JOIN caixas cx ON cx.id=v.caixa_id WHERE v.data BETWEEN ? AND ?")
    args = [x.q.get("de", "0000"), x.q.get("ate", "9999") + " 99"]
    if PAPEIS[x.u["papel"]] < 2:  # operador de caixa só vê as próprias vendas
        sql += " AND v.usuario_id=?"
        args.append(x.u["id"])
    elif x.q.get("usuario", "").isdigit():
        sql += " AND v.usuario_id=?"
        args.append(int(x.q["usuario"]))
    q = x.q.get("q", "").strip()
    if q:
        sql += " AND (CAST(v.id AS TEXT)=? OR cl.nome LIKE ?)"
        args += [q, f"%{q}%"]
    return linhas(x.c.execute(sql + " ORDER BY v.id DESC LIMIT 500", args))


@rota("GET", r"/api/vendas/(\d+)", "caixa")
def r_venda_ver(x):
    v = venda_completa(x.c, int(x.m[0]))
    if PAPEIS[x.u["papel"]] < 2 and v["usuario_id"] != x.u["id"]:
        raise Erro("Sem permissão", 403)
    return v


@rota("POST", r"/api/vendas/(\d+)/cancelar", "gerente")
def r_venda_cancelar(x):
    vid = int(x.m[0])
    with Tx(x.c) as c:
        v = venda_completa(c, vid)
        if v["status"] != "ok":
            raise Erro("Venda já cancelada")
        cx = uma(c.execute("SELECT status FROM caixas WHERE id=?", (v["caixa_id"],)))
        c.execute("UPDATE vendas SET status='cancelada', cancelada_em=?, cancelada_por=?, motivo=? WHERE id=?",
                  (agora(), x.u["id"], txt(x.body.get("motivo")), vid))
        for i in v["itens"]:
            c.execute("UPDATE produtos SET estoque=round(estoque+?,3) WHERE id=?", (i["qtd"], i["produto_id"]))
            mov(c, i["produto_id"], "cancel", i["qtd"], f"Cancelamento venda nº {vid}", x.u["id"])
        fiado = sum(p["valor"] for p in v["pags"] if p["forma"] == "fiado")
        if fiado and v["cliente_id"]:
            c.execute("UPDATE clientes SET saldo=max(0, round(saldo-?,2)) WHERE id=?", (fiado, v["cliente_id"]))
        if cx and cx["status"] == "fechado":
            # caixa já fechado: o dinheiro devolvido sai como sangria no caixa de quem cancelou (se aberto)
            din = r2(sum(p["valor"] for p in v["pags"] if p["forma"] == "dinheiro") - v["troco"])
            meu = meu_caixa(c, x.u["id"])
            if din > 0 and meu:
                c.execute("INSERT INTO caixa_movs(caixa_id,tipo,valor,obs,data) VALUES(?,?,?,?,?)",
                          (meu["id"], "sangria", din, f"Devolução venda nº {vid}", agora()))
    return venda_completa(x.c, vid)


# --- painel e relatórios
def periodo(c, de, ate):
    a = (de, ate + " 99")
    t = c.execute("SELECT COUNT(*) n, COALESCE(SUM(total),0) fat, COALESCE(SUM(descon),0) dsc FROM vendas WHERE status='ok' AND data BETWEEN ? AND ?", a).fetchone()
    custo = c.execute("SELECT COALESCE(SUM(i.qtd*i.custo),0) FROM venda_itens i JOIN vendas v ON v.id=i.venda_id "
                      "WHERE v.status='ok' AND v.data BETWEEN ? AND ?", a).fetchone()[0]
    return {"n": t["n"], "fat": r2(t["fat"]), "desc": r2(t["dsc"]), "lucro": r2(t["fat"] - custo)}


@rota("GET", "/api/painel", "gerente")
def r_painel(x):
    c, h = x.c, hoje()
    ontem = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    dias = []
    for i in range(6, -1, -1):
        d = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
        dias.append({"dia": d, **periodo(c, d, d)})
    lim = (datetime.now() + timedelta(days=15)).strftime("%Y-%m-%d")
    return {
        "hoje": periodo(c, h, h), "ontem": periodo(c, ontem, ontem), "dias": dias,
        "baixo": linhas(c.execute("SELECT id,nome,estoque,min,un FROM produtos WHERE ativo=1 AND estoque<=min ORDER BY estoque/(min+0.001) LIMIT 50")),
        "vencendo": linhas(c.execute("SELECT id,nome,validade FROM produtos WHERE ativo=1 AND validade<>'' AND validade<=? ORDER BY validade LIMIT 50", (lim,))),
        "fiado": r2(c.execute("SELECT COALESCE(SUM(saldo),0) FROM clientes").fetchone()[0]),
        "devedores": c.execute("SELECT COUNT(*) FROM clientes WHERE saldo>0").fetchone()[0],
        "abertos": r_caixas(x)["abertos"],
    }


@rota("GET", "/api/relatorio", "gerente")
def r_relatorio(x):
    c = x.c
    de, ate = data_ok(x.q.get("de")) or hoje(), data_ok(x.q.get("ate")) or hoje()
    a = (de, ate + " 99")
    base = "FROM venda_itens i JOIN vendas v ON v.id=i.venda_id WHERE v.status='ok' AND v.data BETWEEN ? AND ?"
    # rateia o desconto da venda proporcionalmente entre os itens
    val = "i.qtd*i.preco*(CASE WHEN v.sub>0 THEN v.total/v.sub ELSE 1 END)"
    cats = linhas(c.execute(f"SELECT COALESCE(i.cat,'Outros') k, SUM({val}) v {base} GROUP BY 1 ORDER BY 2 DESC", a))
    top = linhas(c.execute(f"SELECT i.nome, i.un, SUM(i.qtd) q, SUM({val}) v, SUM({val}-i.qtd*i.custo) l {base} GROUP BY i.produto_id, i.nome ORDER BY v DESC LIMIT 20", a))
    formas = {r["forma"]: r["s"] for r in c.execute("SELECT p.forma, SUM(p.valor) s FROM venda_pags p JOIN vendas v ON v.id=p.venda_id "
                                                     "WHERE v.status='ok' AND v.data BETWEEN ? AND ? GROUP BY p.forma", a)}
    troco = c.execute("SELECT COALESCE(SUM(troco),0) FROM vendas WHERE status='ok' AND data BETWEEN ? AND ?", a).fetchone()[0]
    if "dinheiro" in formas:
        formas["dinheiro"] -= troco
    ops = linhas(c.execute("SELECT u.nome k, COUNT(*) n, SUM(v.total) v FROM vendas v JOIN usuarios u ON u.id=v.usuario_id "
                           "WHERE v.status='ok' AND v.data BETWEEN ? AND ? GROUP BY u.id ORDER BY v DESC", a))
    canc = c.execute("SELECT COUNT(*), COALESCE(SUM(total),0) FROM vendas WHERE status='cancelada' AND data BETWEEN ? AND ?", a).fetchone()
    return {"de": de, "ate": ate, "tot": periodo(c, de, ate), "cats": cats, "top": top,
            "formas": [{"k": k, "v": r2(v)} for k, v in sorted(formas.items(), key=lambda t: -t[1])],
            "operadores": ops, "cancel": {"n": canc[0], "v": r2(canc[1])}}


@rota("GET", "/api/backup", "admin")
def r_backup(x):
    tmp = os.path.join(BACKUPS, "_download.db")
    dst = sqlite3.connect(tmp)
    x.c.backup(dst)
    dst.close()
    with open(tmp, "rb") as f:
        dados = f.read()
    os.remove(tmp)
    x.arquivo = (f"backup-mercado-{hoje()}.db", dados)
    return None


# ---------------------------------------------------------------- HTTP
class Ctx:
    pass


class Handler(BaseHTTPRequestHandler):
    server_version = "Mercado/1.0"

    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else "") and not str(args[1] if len(args) > 1 else "").startswith("2"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, body, ctype="application/json; charset=utf-8", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._api("GET")

    def do_POST(self):
        self._api("POST")

    def do_PUT(self):
        self._api("PUT")

    def do_DELETE(self):
        self._api("DELETE")

    def _api(self, metodo):
        url = urlparse(self.path)
        if not url.path.startswith("/api/"):
            if metodo != "GET":
                return self._send(405, b"{}")
            if url.path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            return self._send(404, b"Nao encontrado", "text/plain")
        x = Ctx()
        x.cookie = None
        x.arquivo = None
        x.q = {k: v[0] for k, v in parse_qs(url.query).items()}
        c = conectar()
        x.c = c
        try:
            # proteção simples contra requisições de outros sites
            if metodo != "GET" and self.headers.get("X-Requested-With") != "mercado":
                raise Erro("Requisição recusada", 403)
            n = int(self.headers.get("Content-Length") or 0)
            if n > 2_000_000:
                raise Erro("Requisição muito grande", 413)
            raw = self.rfile.read(n) if n else b""
            x.body = json.loads(raw) if raw else {}
            if not isinstance(x.body, dict):
                raise Erro("JSON inválido")
            ck = SimpleCookie(self.headers.get("Cookie") or "")
            x.token = ck["sid"].value if "sid" in ck else None
            x.u = None
            if x.token:
                x.u = uma(c.execute("SELECT u.id,u.nome,u.login,u.papel FROM sessoes s JOIN usuarios u ON u.id=s.usuario_id "
                                    "WHERE s.token=? AND s.expira>? AND u.ativo=1", (x.token, agora())))

            def cria_sessao(uid):
                tok = secrets.token_urlsafe(32)
                c.execute("INSERT INTO sessoes VALUES(?,?,?)", (tok, uid, (datetime.now() + timedelta(hours=SESSAO_HORAS)).strftime("%Y-%m-%d %H:%M:%S")))
                x.cookie = f"sid={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSAO_HORAS * 3600}"
                x.u = uma(c.execute("SELECT id,nome,login,papel FROM usuarios WHERE id=?", (uid,)))
                return r_estado(x)
            x.cria_sessao = cria_sessao

            for met, rx, papel, f in ROTAS:
                if met != metodo:
                    continue
                m = rx.match(url.path)
                if not m:
                    continue
                x.m = m.groups()
                if papel:
                    if not x.u:
                        raise Erro("Sessão expirada. Entre novamente.", 401)
                    if PAPEIS[x.u["papel"]] < PAPEIS[papel]:
                        raise Erro("Seu usuário não tem permissão para isso", 403)
                res = f(x)
                if x.arquivo:
                    nome, dados = x.arquivo
                    return self._send(200, dados, "application/octet-stream", {"Content-Disposition": f'attachment; filename="{nome}"'})
                extra = {"Set-Cookie": x.cookie} if x.cookie else None
                return self._send(200, json.dumps(res, ensure_ascii=False).encode(), extra=extra)
            raise Erro("Rota não encontrada", 404)
        except Erro as e:
            self._send(e.status, json.dumps({"erro": str(e)}, ensure_ascii=False).encode())
        except sqlite3.IntegrityError:
            self._send(400, json.dumps({"erro": "Registro duplicado ou em uso (ex.: login ou código já existe)"}, ensure_ascii=False).encode())
        except json.JSONDecodeError:
            self._send(400, b'{"erro":"JSON invalido"}')
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._send(500, json.dumps({"erro": "Erro interno: " + str(e)}, ensure_ascii=False).encode())
        finally:
            c.close()


def ips_locais():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips)


def main():
    iniciar_banco()
    threading.Thread(target=backup_automatico, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORTA), Handler)
    srv.daemon_threads = True
    print("=" * 60)
    print("  Sistema de Mercado rodando")
    print(f"  Neste computador:   http://localhost:{PORTA}")
    for ip in ips_locais():
        print(f"  Nos outros caixas:  http://{ip}:{PORTA}")
    print(f"  Banco de dados:     {DB}")
    print("  Para parar: feche esta janela ou aperte Ctrl+C")
    print("=" * 60)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor parado.")


if __name__ == "__main__":
    main()
