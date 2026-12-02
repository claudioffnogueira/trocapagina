"""
TrocaPágina - grafo no Neo4j alimentado a partir do MongoDB.

O script:
  1. lê os usuários e os livros do MongoDB Atlas (banco "trocapagina");
  2. converte os documentos em um grafo:
       usuarios            -> vértice  (:Usuario)
       livros              -> vértice  (:Livro)
       livros.proprietarioId       -> relação (Usuario)-[:ANUNCIOU]->(Livro)
       usuarios.interesses[]       -> relação (Usuario)-[:TEM_INTERESSE_EM]->(Livro)
  3. grava tudo no Neo4j (Aura) usando MERGE, então pode rodar várias vezes
     sem duplicar nada;
  4. mostra um resumo com a quantidade de vértices e relações criados.

O MongoDB continua sendo a fonte da verdade; o Neo4j guarda as relações
entre usuários e livros.

Uso:
    python scripts/neo4j_grafo.py            # sincroniza (cria/atualiza)
    python scripts/neo4j_grafo.py --reset    # apaga o grafo antes de recriar
"""
import argparse
import os
import sys
from datetime import timezone
from pathlib import Path

from dotenv import load_dotenv
from neo4j import GraphDatabase
from neo4j.exceptions import DriverError, Neo4jError
from pymongo import MongoClient
from pymongo.errors import PyMongoError

NOME_BANCO = "trocapagina"
RAIZ_PROJETO = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Comandos Cypher (UNWIND $linhas = processa uma lista inteira de uma vez)
# ---------------------------------------------------------------------------
CQL_RESTRICOES = [
    "CREATE CONSTRAINT usuario_email IF NOT EXISTS "
    "FOR (u:Usuario) REQUIRE u.email IS UNIQUE",
    "CREATE CONSTRAINT livro_mongo_id IF NOT EXISTS "
    "FOR (l:Livro) REQUIRE l.mongoId IS UNIQUE",
]

CQL_USUARIOS = """
UNWIND $linhas AS l
MERGE (u:Usuario {email: l.email})
SET u.nome = l.nome, u.cidade = l.cidade
"""

CQL_LIVROS = """
UNWIND $linhas AS l
MERGE (b:Livro {mongoId: l.id})
SET b.titulo = l.titulo, b.autor = l.autor, b.genero = l.genero,
    b.ano = l.ano, b.estado = l.estado, b.status = l.status
"""

CQL_ANUNCIOU = """
UNWIND $linhas AS l
MATCH (u:Usuario {email: l.email}), (b:Livro {mongoId: l.livro})
MERGE (u)-[:ANUNCIOU]->(b)
"""

# A modalidade faz parte da chave da relação: o mesmo usuário pode ter, por
# exemplo, interesse de troca e de empréstimo no mesmo livro.
CQL_INTERESSES = """
UNWIND $linhas AS l
MATCH (u:Usuario {email: l.email}), (b:Livro {mongoId: l.livro})
MERGE (u)-[r:TEM_INTERESSE_EM {modalidade: l.modalidade}]->(b)
SET r.status = l.status, r.mensagem = l.mensagem, r.dataCriacao = l.data
"""


# ---------------------------------------------------------------------------
# Conexões
# ---------------------------------------------------------------------------
def conectar_mongo():
    """Lê MONGODB_URI (do ambiente ou do .env) e conecta ao cluster."""
    load_dotenv(RAIZ_PROJETO / ".env")
    uri = os.getenv("MONGODB_URI")
    if not uri:
        sys.exit("Erro: defina MONGODB_URI (veja o arquivo .env.example).")
    cliente = MongoClient(uri, serverSelectionTimeoutMS=10000)
    cliente.admin.command("ping")  # falha cedo se a conexão não funcionar
    return cliente


def conectar_neo4j():
    """
    Lê as variáveis do Aura (NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD,
    NEO4J_DATABASE) e conecta. Devolve (driver, nome_do_banco).
    """
    load_dotenv(RAIZ_PROJETO / ".env")
    uri = os.getenv("NEO4J_URI")
    usuario = os.getenv("NEO4J_USERNAME") or os.getenv("NEO4J_USER") or "neo4j"
    senha = os.getenv("NEO4J_PASSWORD")
    banco = os.getenv("NEO4J_DATABASE") or None  # None = banco padrão
    if not uri or not senha:
        sys.exit("Erro: defina NEO4J_URI e NEO4J_PASSWORD (veja o .env.example).")
    driver = GraphDatabase.driver(uri, auth=(usuario, senha))
    driver.verify_connectivity()  # falha cedo se a conexão não funcionar
    return driver, banco


# ---------------------------------------------------------------------------
# Leitura do MongoDB e conversão para "linhas" do grafo
# ---------------------------------------------------------------------------
def com_fuso(data):
    """O Mongo devolve datas sem fuso (UTC); marca como UTC para o Neo4j."""
    if data is not None and data.tzinfo is None:
        return data.replace(tzinfo=timezone.utc)
    return data


def ler_mongo(db):
    """Devolve as listas de usuários, livros, anúncios e interesses."""
    usuarios = list(db.usuarios.find({}))
    livros = list(db.livros.find({}))

    # proprietarioId guarda o _id do usuário; no grafo a chave é o e-mail
    email_por_id = {u["_id"]: u["email"] for u in usuarios}

    nos_usuarios = [
        {"email": u["email"], "nome": u.get("nome"), "cidade": u.get("cidade")}
        for u in usuarios
    ]
    nos_livros = [
        {
            "id": str(b["_id"]),
            "titulo": b.get("titulo"),
            "autor": b.get("autor"),
            "genero": b.get("genero"),
            "ano": b.get("anoPublicacao"),
            "estado": b.get("estadoConservacao"),
            "status": b.get("status"),
        }
        for b in livros
    ]
    anunciou = [
        {"email": email_por_id[b["proprietarioId"]], "livro": str(b["_id"])}
        for b in livros
        if b.get("proprietarioId") in email_por_id
    ]
    interesses = [
        {
            "email": u["email"],
            "livro": str(i["livroId"]),
            "modalidade": i.get("modalidadeDesejada"),
            "status": i.get("status"),
            "mensagem": i.get("mensagem"),
            "data": com_fuso(i.get("dataCriacao")),
        }
        for u in usuarios
        for i in u.get("interesses", [])
    ]
    return nos_usuarios, nos_livros, anunciou, interesses


# ---------------------------------------------------------------------------
# Escrita no Neo4j
# ---------------------------------------------------------------------------
def limpar_grafo(sessao):
    """Apaga todos os nós/relações e a restrição antiga baseada em título."""
    sessao.run("MATCH (n) DETACH DELETE n").consume()
    sessao.run("DROP CONSTRAINT livro_titulo IF EXISTS").consume()
    print("  grafo apagado")


def gravar_grafo(sessao, usuarios, livros, anunciou, interesses):
    for comando in CQL_RESTRICOES:
        sessao.run(comando).consume()
    sessao.run(CQL_USUARIOS, linhas=usuarios).consume()
    sessao.run(CQL_LIVROS, linhas=livros).consume()
    sessao.run(CQL_ANUNCIOU, linhas=anunciou).consume()
    sessao.run(CQL_INTERESSES, linhas=interesses).consume()


def contar(sessao, cypher):
    return sessao.run(cypher).single()["total"]


def mostrar_resumo(sessao):
    print("\nResumo do grafo:")
    print("  vértices Usuario:", contar(sessao, "MATCH (n:Usuario) RETURN count(n) AS total"))
    print("  vértices Livro:  ", contar(sessao, "MATCH (n:Livro) RETURN count(n) AS total"))
    print("  relações ANUNCIOU:        ",
          contar(sessao, "MATCH ()-[r:ANUNCIOU]->() RETURN count(r) AS total"))
    print("  relações TEM_INTERESSE_EM:",
          contar(sessao, "MATCH ()-[r:TEM_INTERESSE_EM]->() RETURN count(r) AS total"))


# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Sincroniza o MongoDB do TrocaPágina com um grafo no Neo4j.")
    parser.add_argument("--reset", action="store_true",
                        help="apaga TODO o grafo do Neo4j antes de recriar")
    args = parser.parse_args()

    driver = None
    try:
        cliente = conectar_mongo()
        driver, banco_neo4j = conectar_neo4j()

        print("Lendo o MongoDB...")
        usuarios, livros, anunciou, interesses = ler_mongo(cliente[NOME_BANCO])
        print(f"  {len(usuarios)} usuários, {len(livros)} livros, "
              f"{len(anunciou)} anúncios, {len(interesses)} interesses")

        print("Gravando no Neo4j...")
        with driver.session(database=banco_neo4j) as sessao:
            if args.reset:
                limpar_grafo(sessao)
            gravar_grafo(sessao, usuarios, livros, anunciou, interesses)
            mostrar_resumo(sessao)
    except PyMongoError as erro:
        sys.exit(f"Erro do MongoDB: {erro}")
    except (Neo4jError, DriverError) as erro:
        sys.exit(f"Erro do Neo4j: {erro}")
    finally:
        if driver is not None:
            driver.close()


if __name__ == "__main__":
    main()
