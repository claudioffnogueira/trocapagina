"""
TrocaPágina - análises avançadas no grafo do Neo4j.

  1. RECOMENDAÇÃO ... livros sugeridos a um usuário (consulta Cypher)
  2. CENTRALIDADE ... PageRank: quais usuários são mais importantes na rede
  3. CAMINHO ........ menor caminho entre dois usuários (busca em largura)

Interesses com status "recusado" são ignorados nas análises de rede.
O Aura Free não tem a biblioteca GDS, então PageRank e caminho são
implementados em Python sobre as relações lidas do Neo4j.

Uso:
    python scripts/neo4j_analise.py
    python scripts/neo4j_analise.py --email carlos.souza@example.com
    python scripts/neo4j_analise.py --de ana.lima@example.com --para joao.alves@example.com
"""
import argparse
import os
import sys
from collections import deque
from pathlib import Path

from dotenv import load_dotenv
from neo4j import GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError

RAIZ_PROJETO = Path(__file__).resolve().parent.parent

# Livros disponíveis dos gêneros que o usuário já anunciou ou quer (afinidade),
# com bônus para quem tem interesses em comum com ele (usuários parecidos).
CQL_RECOMENDACAO = """
MATCH (u:Usuario {email: $email})-[:TEM_INTERESSE_EM|ANUNCIOU]->(g:Livro)
WITH u, g.genero AS genero, count(*) AS afinidade
MATCH (rec:Livro {genero: genero})<-[:ANUNCIOU]-(dono:Usuario)
WHERE rec.status = 'disponivel'
  AND NOT (u)-[:TEM_INTERESSE_EM]->(rec)
  AND NOT (u)-[:ANUNCIOU]->(rec)
OPTIONAL MATCH (u)-[:TEM_INTERESSE_EM]->(:Livro)<-[:TEM_INTERESSE_EM]-(v:Usuario)
               -[:TEM_INTERESSE_EM]->(rec)
WHERE v <> u
RETURN rec.titulo AS titulo, rec.genero AS genero, dono.nome AS dono,
       afinidade, count(DISTINCT v) AS parecidos,
       afinidade + 2 * count(DISTINCT v) AS pontos
ORDER BY pontos DESC, titulo
"""

# Arestas usuário -> usuário: "A tem interesse em um livro anunciado por B"
CQL_ARESTAS = """
MATCH (a:Usuario)-[r:TEM_INTERESSE_EM]->(:Livro)<-[:ANUNCIOU]-(b:Usuario)
WHERE r.status <> 'recusado' AND a <> b
RETURN a.email AS de, b.email AS para
"""

CQL_NOMES = "MATCH (u:Usuario) RETURN u.email AS email, u.nome AS nome"


def conectar_neo4j():
    load_dotenv(RAIZ_PROJETO / ".env")
    uri = os.getenv("NEO4J_URI")
    usuario = os.getenv("NEO4J_USERNAME") or os.getenv("NEO4J_USER") or "neo4j"
    senha = os.getenv("NEO4J_PASSWORD")
    banco = os.getenv("NEO4J_DATABASE") or None
    if not uri or not senha:
        sys.exit("Erro: defina NEO4J_URI e NEO4J_PASSWORD (veja o .env.example).")
    driver = GraphDatabase.driver(uri, auth=(usuario, senha))
    driver.verify_connectivity()
    return driver, banco


# --------------------------------------------------------------------------
# 1. Recomendação
# --------------------------------------------------------------------------
def recomendar(sessao, email):
    print(f"=== 1) Recomendação para {email} ===")
    resultado = list(sessao.run(CQL_RECOMENDACAO, email=email))
    if not resultado:
        print("  Nenhuma recomendação encontrada.\n")
    for r in resultado:
        print(f"  - {r['titulo']} ({r['genero']}) | dono: {r['dono']} | "
              f"pontos: {r['pontos']} (afinidade {r['afinidade']}, "
              f"usuários parecidos {r['parecidos']})")
    print()


# --------------------------------------------------------------------------
# 2. Centralidade (PageRank)
# --------------------------------------------------------------------------
def pagerank(nos, arestas, d=0.85, iteracoes=50):
    """Cada usuário reparte sua importância entre os donos dos livros que quis."""
    n = len(nos)
    pr = {x: 1 / n for x in nos}
    saida = {x: [] for x in nos}
    for a, b in arestas:
        saida[a].append(b)
    for _ in range(iteracoes):
        novo = {x: (1 - d) / n for x in nos}
        for x in nos:
            alvos = saida[x] or nos  # sem saída: reparte entre todos
            for alvo in alvos:
                novo[alvo] += d * pr[x] / len(alvos)
        pr = novo
    return pr


def mostrar_centralidade(nomes, arestas):
    print("=== 2) Centralidade (PageRank) ===")
    pr = pagerank(list(nomes), arestas)
    for email in sorted(pr, key=pr.get, reverse=True):
        recebidos = sum(1 for _, b in arestas if b == email)
        print(f"  {nomes[email]:<24} PageRank: {pr[email]:.3f} | "
              f"interesses recebidos: {recebidos}")
    print()


# --------------------------------------------------------------------------
# 3. Menor caminho (busca em largura)
# --------------------------------------------------------------------------
def menor_caminho(arestas, origem, destino):
    vizinhos = {}
    for a, b in arestas:
        vizinhos.setdefault(a, set()).add(b)
        vizinhos.setdefault(b, set()).add(a)
    pai = {origem: None}
    fila = deque([origem])
    while fila:
        x = fila.popleft()
        for y in vizinhos.get(x, ()):
            if y not in pai:
                pai[y] = x
                fila.append(y)
    if destino not in pai:
        return None
    caminho = []
    while destino is not None:
        caminho.append(destino)
        destino = pai[destino]
    return caminho[::-1]


def mostrar_caminho(nomes, arestas, origem, destino):
    print(f"=== 3) Menor caminho: {origem} -> {destino} ===")
    if origem not in nomes or destino not in nomes:
        print("  Usuário não encontrado no grafo.\n")
        return
    caminho = menor_caminho(arestas, origem, destino)
    if caminho is None:
        print("  Não há caminho entre os dois usuários.\n")
    else:
        print(f"  {len(caminho) - 1} salto(s): "
              + " -> ".join(nomes[e] for e in caminho) + "\n")


# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Análises do grafo do TrocaPágina.")
    parser.add_argument("--email", default="ana.lima@example.com",
                        help="usuário que receberá recomendações")
    parser.add_argument("--de", default="ana.lima@example.com",
                        help="origem do menor caminho")
    parser.add_argument("--para", default="joao.alves@example.com",
                        help="destino do menor caminho")
    args = parser.parse_args()

    driver = None
    try:
        driver, banco = conectar_neo4j()
        with driver.session(database=banco) as sessao:
            nomes = {r["email"]: r["nome"] for r in sessao.run(CQL_NOMES)}
            arestas = [(r["de"], r["para"]) for r in sessao.run(CQL_ARESTAS)]
            recomendar(sessao, args.email)
            mostrar_centralidade(nomes, arestas)
            mostrar_caminho(nomes, arestas, args.de, args.para)
    except (Neo4jError, DriverError) as erro:
        sys.exit(f"Erro do Neo4j: {erro}")
    finally:
        if driver is not None:
            driver.close()


if __name__ == "__main__":
    main()
