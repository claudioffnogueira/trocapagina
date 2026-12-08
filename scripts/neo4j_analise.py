"""
TrocaPágina - análise avançada do grafo no Neo4j.

Lê o grafo criado por scripts/neo4j_grafo.py e executa:

  1. RECOMENDAÇÃO ..... livros sugeridos a um usuário (filtragem colaborativa
                        + afinidade de gênero + mesma cidade), em Cypher;
  2. TROCAS ........... ciclos de interesse: pares (A quer o livro de B e B quer
                        o de A) e ciclos de 3 pessoas, em Cypher;
  3. CENTRALIDADE ..... grau (usuários e livros) e PageRank dos usuários;
  4. COMUNIDADES ...... componentes conexos e Label Propagation;
  5. CAMINHOS ......... menor caminho entre dois usuários (BFS), passando pelos
                        livros que os ligam.

O Aura Free não inclui a biblioteca GDS, por isso PageRank, comunidades e
caminhos são implementados aqui em Python puro, sobre o grafo lido do Neo4j.
Interesses com status "recusado" são ignorados nas análises de rede.

Uso:
    python scripts/neo4j_analise.py
    python scripts/neo4j_analise.py --analise recomendacao --email carlos.souza@example.com
    python scripts/neo4j_analise.py --analise caminho --de ana.lima@example.com --para joao.alves@example.com
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict, deque
from pathlib import Path

from dotenv import load_dotenv
from neo4j import GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError

RAIZ_PROJETO = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Consultas Cypher
# ---------------------------------------------------------------------------
CQL_USUARIOS = "MATCH (u:Usuario) RETURN u.email AS email, u.nome AS nome, u.cidade AS cidade"
CQL_LIVROS = ("MATCH (b:Livro) RETURN b.mongoId AS id, b.titulo AS titulo, "
              "b.genero AS genero, b.status AS status")
CQL_ANUNCIOU = ("MATCH (u:Usuario)-[:ANUNCIOU]->(b:Livro) "
                "RETURN u.email AS email, b.mongoId AS livro")
CQL_INTERESSES = ("MATCH (u:Usuario)-[r:TEM_INTERESSE_EM]->(b:Livro) "
                  "RETURN u.email AS email, b.mongoId AS livro, "
                  "r.modalidade AS modalidade, r.status AS status")

# Recomendação colaborativa: livros que quem tem interesses em comum com o
# usuário também quis (pontua pela quantidade de interesses em comum).
CQL_REC_COLABORATIVA = """
MATCH (u:Usuario {email: $email})-[:TEM_INTERESSE_EM]->(:Livro)
      <-[:TEM_INTERESSE_EM]-(v:Usuario)
WHERE v <> u
WITH u, v, count(*) AS comuns
MATCH (v)-[:TEM_INTERESSE_EM]->(rec:Livro)<-[:ANUNCIOU]-(dono:Usuario)
WHERE rec.status = 'disponivel'
  AND NOT (u)-[:TEM_INTERESSE_EM]->(rec)
  AND NOT (u)-[:ANUNCIOU]->(rec)
RETURN rec.mongoId AS id, rec.titulo AS titulo, rec.autor AS autor,
       rec.genero AS genero, dono.nome AS dono, dono.cidade AS cidade,
       sum(comuns) AS pontos, collect(DISTINCT v.nome) AS via
"""

# Afinidade de gênero: gêneros dos livros que o usuário anunciou ou quer.
CQL_REC_GENERO = """
MATCH (u:Usuario {email: $email})-[:TEM_INTERESSE_EM|ANUNCIOU]->(g:Livro)
WITH u, g.genero AS genero, count(*) AS afinidade
MATCH (rec:Livro {genero: genero})<-[:ANUNCIOU]-(dono:Usuario)
WHERE rec.status = 'disponivel'
  AND NOT (u)-[:TEM_INTERESSE_EM]->(rec)
  AND NOT (u)-[:ANUNCIOU]->(rec)
RETURN rec.mongoId AS id, rec.titulo AS titulo, rec.autor AS autor,
       rec.genero AS genero, dono.nome AS dono, dono.cidade AS cidade,
       afinidade
"""

CQL_CIDADE_USUARIO = "MATCH (u:Usuario {email: $email}) RETURN u.nome AS nome, u.cidade AS cidade"

# Troca direta: A quer um livro de B e B quer um livro de A.
CQL_TROCA_PAR = """
MATCH (a:Usuario)-[i1:TEM_INTERESSE_EM]->(lb:Livro)<-[:ANUNCIOU]-(b:Usuario),
      (b)-[i2:TEM_INTERESSE_EM]->(la:Livro)<-[:ANUNCIOU]-(a)
WHERE a.email < b.email
  AND i1.status <> 'recusado' AND i2.status <> 'recusado'
RETURN a.nome AS a, la.titulo AS livro_a, i2.modalidade AS mod_b,
       b.nome AS b, lb.titulo AS livro_b, i1.modalidade AS mod_a
"""

# Troca em ciclo de 3: A quer livro de B, B quer livro de C, C quer livro de A.
# "a.email < b.email AND a.email < c.email" evita repetir o mesmo ciclo girado.
CQL_TROCA_TRIO = """
MATCH (a:Usuario)-[i1:TEM_INTERESSE_EM]->(lb:Livro)<-[:ANUNCIOU]-(b:Usuario),
      (b)-[i2:TEM_INTERESSE_EM]->(lc:Livro)<-[:ANUNCIOU]-(c:Usuario),
      (c)-[i3:TEM_INTERESSE_EM]->(la:Livro)<-[:ANUNCIOU]-(a)
WHERE a.email < b.email AND a.email < c.email
  AND a <> b AND b <> c AND a <> c
  AND i1.status <> 'recusado' AND i2.status <> 'recusado'
  AND i3.status <> 'recusado'
RETURN a.nome AS a, b.nome AS b, c.nome AS c,
       lb.titulo AS livro_de_b, lc.titulo AS livro_de_c, la.titulo AS livro_de_a
"""

CQL_GRAU_LIVROS = """
MATCH (b:Livro)
OPTIONAL MATCH (:Usuario)-[r:TEM_INTERESSE_EM]->(b)
WHERE r.status <> 'recusado'
RETURN b.titulo AS titulo, count(r) AS interesses
ORDER BY interesses DESC, titulo
"""


# ---------------------------------------------------------------------------
# Conexão
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# Carga do grafo para memória (usado por centralidade/comunidades/caminhos)
# ---------------------------------------------------------------------------
class Grafo:
    def __init__(self, sessao):
        self.usuarios = {r["email"]: dict(r) for r in sessao.run(CQL_USUARIOS)}
        self.livros = {r["id"]: dict(r) for r in sessao.run(CQL_LIVROS)}
        self.dono = {r["livro"]: r["email"] for r in sessao.run(CQL_ANUNCIOU)}
        self.interesses = [dict(r) for r in sessao.run(CQL_INTERESSES)]

        # Projeção usuário -> usuário: interessado -> dono do livro
        # (peso = número de interesses ativos)
        self.arestas: dict[tuple[str, str], float] = defaultdict(float)
        for i in self.interesses:
            dono = self.dono.get(i["livro"])
            if i["status"] == "recusado" or dono is None or dono == i["email"]:
                continue
            self.arestas[(i["email"], dono)] += 1.0

        # Grafo bipartido (usuários + livros), não direcionado, para caminhos.
        # Cada vizinho guarda a seta já formatada, vista a partir do nó de origem.
        self.vizinhos: dict[tuple, list] = defaultdict(list)
        for livro, email in self.dono.items():
            u, b = ("U", email), ("L", livro)
            self.vizinhos[u].append((b, "-[ANUNCIOU]->"))
            self.vizinhos[b].append((u, "<-[ANUNCIOU]-"))
        for i in self.interesses:
            u, b = ("U", i["email"]), ("L", i["livro"])
            rel = f"-[TEM_INTERESSE_EM: {i['modalidade']}]->"
            rel_inv = f"<-[TEM_INTERESSE_EM: {i['modalidade']}]-"
            self.vizinhos[u].append((b, rel))
            self.vizinhos[b].append((u, rel_inv))

    def nome(self, email):
        return self.usuarios.get(email, {}).get("nome", email)

    def rotulo(self, no):
        tipo, chave = no
        if tipo == "U":
            return f"{self.nome(chave)} (usuário)"
        return f"\"{self.livros.get(chave, {}).get('titulo', chave)}\" (livro)"


# ---------------------------------------------------------------------------
# 1. Recomendação
# ---------------------------------------------------------------------------
def recomendar(sessao, email, limite=5):
    print(f"=== 1) Recomendação de livros para {email} ===")
    base = sessao.run(CQL_CIDADE_USUARIO, email=email).single()
    if base is None:
        print("  Usuário não encontrado no grafo.\n")
        return
    cidade = base["cidade"]

    candidatos: dict[str, dict] = {}

    def item(r):
        return candidatos.setdefault(r["id"], {
            "titulo": r["titulo"], "autor": r["autor"], "genero": r["genero"],
            "dono": r["dono"], "cidade": r["cidade"],
            "score": 0.0, "motivos": [],
        })

    for r in sessao.run(CQL_REC_COLABORATIVA, email=email):
        c = item(r)
        c["score"] += 2.0 * r["pontos"]
        c["motivos"].append("quem tem interesses parecidos também quis ("
                            + ", ".join(r["via"]) + ")")
    for r in sessao.run(CQL_REC_GENERO, email=email):
        c = item(r)
        c["score"] += 1.0 * r["afinidade"]
        c["motivos"].append(f"gênero {r['genero']} (afinidade {r['afinidade']})")
    for c in candidatos.values():
        if c["cidade"] == cidade:
            c["score"] += 0.5
            c["motivos"].append(f"mesma cidade ({cidade})")

    ranking = sorted(candidatos.values(), key=lambda c: (-c["score"], c["titulo"]))
    if not ranking:
        print("  Nenhuma recomendação encontrada.\n")
        return
    for c in ranking[:limite]:
        print(f"  - {c['titulo']} ({c['autor']}) | dono: {c['dono']} ({c['cidade']}) "
              f"| pontos: {c['score']:.1f}")
        print(f"      por quê: {'; '.join(c['motivos'])}")
    print()


# ---------------------------------------------------------------------------
# 2. Trocas (ciclos no grafo)
# ---------------------------------------------------------------------------
def encontrar_trocas(sessao):
    print("=== 2) Oportunidades de troca (ciclos de interesse) ===")
    pares = list(sessao.run(CQL_TROCA_PAR))
    trios = list(sessao.run(CQL_TROCA_TRIO))
    if not pares and not trios:
        print("  Nenhum ciclo de interesse encontrado.\n")
        return
    for r in pares:
        print(f"  - Par: {r['a']} dá \"{r['livro_a']}\" ({r['mod_b']}) "
              f"<-> {r['b']} dá \"{r['livro_b']}\" ({r['mod_a']})")
    for r in trios:
        print(f"  - Ciclo de 3: {r['a']} -> \"{r['livro_de_b']}\" ({r['b']}); "
              f"{r['b']} -> \"{r['livro_de_c']}\" ({r['c']}); "
              f"{r['c']} -> \"{r['livro_de_a']}\" ({r['a']})")
    print()


# ---------------------------------------------------------------------------
# 3. Centralidade
# ---------------------------------------------------------------------------
def pagerank(nos, arestas, amortecimento=0.85, iteracoes=100, tolerancia=1e-9):
    """PageRank por iteração de potência; nós sem saída distribuem para todos."""
    n = len(nos)
    pr = {x: 1.0 / n for x in nos}
    saida = {x: 0.0 for x in nos}
    for (a, _), w in arestas.items():
        saida[a] += w
    for _ in range(iteracoes):
        sem_saida = sum(pr[x] for x in nos if saida[x] == 0)
        novo = {x: (1 - amortecimento) / n + amortecimento * sem_saida / n
                for x in nos}
        for (a, b), w in arestas.items():
            novo[b] += amortecimento * pr[a] * w / saida[a]
        delta = sum(abs(novo[x] - pr[x]) for x in nos)
        pr = novo
        if delta < tolerancia:
            break
    return pr


def analisar_centralidade(sessao, g: Grafo):
    print("=== 3) Centralidade ===")
    nos = list(g.usuarios)
    if not nos:
        print("  Grafo vazio.\n")
        return

    grau_in = defaultdict(float)   # interesses recebidos nos livros do usuário
    grau_out = defaultdict(float)  # interesses demonstrados em livros de outros
    for (a, b), w in g.arestas.items():
        grau_out[a] += w
        grau_in[b] += w
    pr = pagerank(nos, g.arestas)

    print("  Usuários (PageRank = importância na rede de interesses):")
    for email in sorted(nos, key=lambda e: -pr[e]):
        print(f"    {g.nome(email):<24} PageRank: {pr[email]:.3f} | "
              f"interesses recebidos: {int(grau_in[email])} | "
              f"demonstrados: {int(grau_out[email])}")

    print("  Livros mais disputados (grau de entrada):")
    for r in sessao.run(CQL_GRAU_LIVROS):
        print(f"    {r['titulo']:<45} {r['interesses']} interesse(s)")
    print()


# ---------------------------------------------------------------------------
# 4. Comunidades
# ---------------------------------------------------------------------------
def vizinhanca_ponderada(nos, arestas):
    viz = {x: defaultdict(float) for x in nos}
    for (a, b), w in arestas.items():
        viz[a][b] += w
        viz[b][a] += w
    return viz


def componentes_conexos(nos, viz):
    visitados, componentes = set(), []
    for inicio in nos:
        if inicio in visitados:
            continue
        comp, fila = [], deque([inicio])
        visitados.add(inicio)
        while fila:
            x = fila.popleft()
            comp.append(x)
            for y in viz[x]:
                if y not in visitados:
                    visitados.add(y)
                    fila.append(y)
        componentes.append(comp)
    return componentes


def label_propagation(nos, viz, max_iter=50):
    """Cada nó adota o rótulo mais frequente (ponderado) entre os vizinhos.
    Ordem fixa e desempate pelo menor rótulo => resultado determinístico."""
    ordem = sorted(nos)
    rotulo = {x: i for i, x in enumerate(ordem)}
    for _ in range(max_iter):
        mudou = False
        for x in ordem:
            if not viz[x]:
                continue
            soma = defaultdict(float)
            for y, w in viz[x].items():
                soma[rotulo[y]] += w
            melhor = min(soma, key=lambda r: (-soma[r], r))
            if melhor != rotulo[x]:
                rotulo[x] = melhor
                mudou = True
        if not mudou:
            break
    grupos = defaultdict(list)
    for x, r in rotulo.items():
        grupos[r].append(x)
    return list(grupos.values())


def analisar_comunidades(g: Grafo):
    print("=== 4) Comunidades ===")
    nos = list(g.usuarios)
    viz = vizinhanca_ponderada(nos, g.arestas)

    comps = componentes_conexos(nos, viz)
    print(f"  Componentes conexos: {len(comps)}")
    for i, comp in enumerate(sorted(comps, key=len, reverse=True), 1):
        print(f"    #{i}: {', '.join(sorted(g.nome(e) for e in comp))}")

    grupos = label_propagation(nos, viz)
    print(f"  Label Propagation: {len(grupos)} comunidade(s)")
    for i, grp in enumerate(sorted(grupos, key=len, reverse=True), 1):
        cidades = sorted({g.usuarios[e]["cidade"] for e in grp})
        print(f"    #{i}: {', '.join(sorted(g.nome(e) for e in grp))} "
              f"| cidades: {', '.join(cidades)}")
    print()


# ---------------------------------------------------------------------------
# 5. Caminhos
# ---------------------------------------------------------------------------
def menor_caminho(g: Grafo, origem, destino):
    """BFS no grafo bipartido usuários/livros. Devolve [(nó, seta_ate_o_proximo)]."""
    inicio, fim = ("U", origem), ("U", destino)
    pai = {inicio: None}
    fila = deque([inicio])
    while fila:
        x = fila.popleft()
        if x == fim:
            break
        for y, seta in g.vizinhos[x]:
            if y not in pai:
                pai[y] = (x, seta)
                fila.append(y)
    if fim not in pai:
        return None
    caminho, no = [], fim
    while pai[no] is not None:
        anterior, seta = pai[no]
        caminho.append((anterior, seta))
        no = anterior
    caminho.reverse()
    caminho.append((fim, None))
    return caminho


def analisar_caminho(g: Grafo, origem, destino):
    print(f"=== 5) Menor caminho: {origem} -> {destino} ===")
    for e in (origem, destino):
        if e not in g.usuarios:
            print(f"  Usuário não encontrado no grafo: {e}\n")
            return
    caminho = menor_caminho(g, origem, destino)
    if caminho is None:
        print("  Não há caminho entre os dois usuários.\n")
        return
    saltos = len(caminho) - 1
    print(f"  Distância: {saltos} relação(ões)")
    for no, seta in caminho:
        print(f"    {g.rotulo(no)}")
        if seta:
            print(f"      {seta}")
    print()


# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Análise avançada do grafo do TrocaPágina (Neo4j).")
    parser.add_argument("--analise", default="todas",
                        choices=["todas", "recomendacao", "trocas",
                                 "centralidade", "comunidades", "caminho"])
    parser.add_argument("--email", default="ana.lima@example.com",
                        help="usuário da recomendação")
    parser.add_argument("--de", default="ana.lima@example.com",
                        help="origem do menor caminho")
    parser.add_argument("--para", default="joao.alves@example.com",
                        help="destino do menor caminho")
    args = parser.parse_args()
    quer = lambda nome: args.analise in ("todas", nome)

    driver = None
    try:
        driver, banco = conectar_neo4j()
        with driver.session(database=banco) as sessao:
            if quer("recomendacao"):
                recomendar(sessao, args.email)
            if quer("trocas"):
                encontrar_trocas(sessao)
            if quer("centralidade") or quer("comunidades") or quer("caminho"):
                g = Grafo(sessao)
                if quer("centralidade"):
                    analisar_centralidade(sessao, g)
                if quer("comunidades"):
                    analisar_comunidades(g)
                if quer("caminho"):
                    analisar_caminho(g, args.de, args.para)
    except (Neo4jError, DriverError) as erro:
        sys.exit(f"Erro do Neo4j: {erro}")
    finally:
        if driver is not None:
            driver.close()


if __name__ == "__main__":
    main()
