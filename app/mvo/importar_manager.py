"""Importação das planilhas exportadas do Manager (ou de qualquer planilha com os mesmos dados).

Cinco tipos de planilha:
- pessoas: colaboradores (no Manager, perfil FIDELIZADO) e clientes (perfil CLIENTE), com documentos e endereço;
- contas: contas dos colaboradores nos programas, com saldo, custo, login e senha;
- fornecedores: fornecedores de pontos;
- agencias: agências parceiras (com a franquia, que é cadastrada se ainda não existir);
- emissoes: histórico de emissões (não mexe no saldo das contas: o saldo importado já é o de hoje).

As colunas são reconhecidas pelo título, em qualquer ordem, e a linha de títulos pode estar abaixo de
linhas de cabeçalho do relatório. Nada é gravado na conferência: só ao confirmar.
"""
import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..cripto import cifrar
from ..importacao import _contem, _data, _texto
from ..models import Cliente, ProgramaMilhas, Usuario
from ..models_mvo import (Agencia, Colaborador, CompraExterna, ContaPrograma, Emissao, EmissaoPassageiro, Fornecedor,
                          Franquia, Lancamento)
from ..parser import _normalizar
from ..programas import nome_programa, parece_programa
from ..servicos import ajustar_nome, limpar_programas_numero, normalizar_telefone
from . import importar_historico as hist
from .contas import formatar_pontos, lancar, so_digitos
from .emissoes import usuario_do_nome

TIPOS = {
    "pessoas": "Colaboradores (fidelizados) e clientes",
    "contas": "Contas nos programas, com saldo",
    "fornecedores": "Fornecedores de pontos",
    "agencias": "Agências parceiras",
    "emissoes": "Emissões (histórico)",
    **hist.TIPOS,
}

_ENDERECO = [
    ("cep", ("cep",)),
    ("endereco", ("endereco", "logradouro")),
    ("numero_endereco", ("numero",)),
    ("complemento", ("complemento",)),
    ("bairro", ("bairro",)),
    ("cidade", ("cidade", "municipio")),
    ("estado", ("estado", "uf")),
]

# Ordem importa: a primeira regra que bater define a coluna (ex.: "Senha do programa" é senha, não programa).
REGRAS: dict[str, list[tuple[str, tuple[str, ...]]]] = {
    "pessoas": [
        ("perfil", ("perfil", "tipo de cliente", "tipo cliente", "categoria", "tipo")),
        ("cpf", ("cpf", "cnpj", "documento", "doc")),
        ("email", ("e-mail", "email")),
        ("telefone", ("telefone", "celular", "whatsapp", "whats", "fone", "contato")),
        ("pix", ("pix",)),
        ("classificacao", ("classifica", "nivel")),
        ("consolidador", ("consolidador", "indicad", "indicacao", "captador", "grupo")),
        ("ativo", ("ativo", "status", "situacao")),
        ("observacoes", ("observ", "obs", "anotac", "coment")),
        ("rg", ("rg", "identidade", "registro geral")),
        ("data_nascimento", ("nascimento", "aniversario", "data de nasc")),
        *_ENDERECO,
        ("nome", ("nome", "cliente", "fidelizado", "colaborador", "titular", "razao social")),
    ],
    "contas": [
        ("token", ("token",)),
        ("senha", ("senha", "password", "pass")),
        ("email_programa", ("e-mail", "email")),
        ("codigo_conta", ("codigo da conta", "codigo conta", "cod. conta")),
        ("login", ("login", "usuario", "acesso")),
        ("cpf", ("cpf", "documento", "doc")),
        ("custo_total", ("custo total", "valor total", "valor pago", "total pago", "investido")),
        ("custo_milheiro", ("custo", "milheiro", "preco medio", "valor medio", "cpm")),
        ("reservado", ("reservad", "bloquead")),
        ("saldo", ("saldo", "pontos", "milhas", "quantidade", "qtd")),
        ("numero", ("numero", "nº", "n°", "matricula", "cartao", "fidelidade n")),
        ("programa", ("programa", "companhia", "cia", "fidelidade", "plano")),
        ("observacoes", ("observ", "obs", "anotac", "coment")),
        ("nome", ("nome", "colaborador", "fidelizado", "titular", "cliente")),
    ],
    "fornecedores": [
        ("documento", ("cpf", "cnpj", "documento", "doc")),
        ("email", ("e-mail", "email")),
        ("telefone", ("telefone", "celular", "whatsapp", "whats", "fone", "contato")),
        ("pix", ("pix",)),
        ("dias_pagamento", ("prazo", "dias")),
        ("observacoes", ("observ", "obs", "anotac", "coment")),
        ("nome", ("nome", "fornecedor", "razao social", "empresa")),
    ],
    "agencias": [
        ("documento", ("cpf", "cnpj", "documento", "doc")),
        ("email_financeiro", ("e-mail financeiro", "email financeiro", "financeiro")),
        ("email_comercial", ("e-mail", "email")),
        ("telefone2", ("telefone 2", "telefone2", "fone 2", "celular 2")),
        ("telefone", ("telefone", "celular", "whatsapp", "whats", "fone", "contato")),
        ("franquia", ("franquia",)),
        ("tipo_negocio", ("tipo de negocio", "negocio")),
        ("atividades", ("atividade",)),
        ("ativo", ("ativo", "status", "situacao")),
        ("razao_social", ("razao social", "nome completo")),
        ("data_fundacao", ("fundacao", "nascimento")),
        *_ENDERECO,
        ("site", ("site",)),
        ("porte", ("porte",)),
        ("perfil", ("perfil",)),
        ("consolidadora", ("consolidadora",)),
        ("observacoes", ("observ", "obs", "anotac", "coment")),
        ("nome", ("agencia", "nome", "fantasia")),
    ],
    # campos com "_" são reconhecidos só para não serem confundidos com outros (não são gravados)
    "emissoes": [
        ("emissor", ("emissor", "emitida por", "emitido por", "usuario emissor")),
        # quem vendeu (venda para cliente final). O Manager tem "Vendedor 1" e "Vendedor 2": a segunda coluna vem
        # antes, para não cair na regra geral. As duas antes de "preco_venda", que também procura "venda"
        ("vendedores2", ("vendedor 2", "vendedor2", "segundo vendedor", "2o vendedor", "vendedor dois")),
        ("vendedores", ("vendedor", "vendido por", "vendida por", "quem vendeu", "usuario vendedor",
                        "usuario da venda", "responsavel pela venda", "responsavel venda")),
        ("id_manager", ("id emissao", "id da emissao", "id manager", "codigo da emissao", "codigo emissao")),
        ("_cancelamento", ("cancelamento",)),
        ("_cadastro", ("data cadastro", "data de cadastro", "cadastrada em")),
        ("tipo_viagem", ("ida/volta", "ida e volta", "tipo de viagem", "tipo viagem")),
        ("data_volta", ("data volta", "data da volta", "data de volta", "retorno")),
        ("data_ida", ("data do voo", "data voo", "data ida", "data da ida", "data de ida", "embarque em")),
        ("data_emissao", ("data emissao", "data da emissao", "emitida em", "data")),
        ("localizador", ("localizador", "pnr", "reserva", "loc")),
        ("_cidade", ("cidade",)),
        ("cpf_passageiros", ("cpf dos passageiros", "cpfs dos passageiros", "cpf passageiros", "cpf do passageiro",
                             "cpf passageiro")),
        ("qtd_passageiros", ("qtd passageiros", "quantidade de passageiros", "qtd de passageiros", "qtd pax", "pax")),
        ("passageiros", ("passageiro",)),
        ("documento_agencia", ("cpf/cnpj agencia", "cnpj agencia", "cnpj da agencia", "documento agencia")),
        # o agente: quem pediu na agência ("Requisitante" no Manager). Antes de "agencia", para "Agente da agência"
        ("agente", ("requisitante", "agente", "solicitante", "quem pediu")),
        ("agencia", ("agencia",)),
        ("cpf_cliente", ("cpf cliente", "cpf do cliente")),
        ("cliente", ("cliente",)),
        ("_login", ("login",)),
        ("cpf_titular", ("cpf titular", "cpf do titular", "cpf colaborador", "cpf do colaborador", "cpf da conta")),
        ("titular", ("titular", "colaborador", "fidelizado")),
        ("programa", ("programa",)),
        ("_milheiro", ("custo medio", "milheiro")),
        ("pontos", ("pontos", "milhas")),
        ("taxa_embarque", ("embarque",)),
        ("taxa_bagagem", ("bagagem",)),
        ("taxa_cartao", ("cartao",)),
        ("_outros", ("consignacao", "investidor", "valor servico", "outro servico", "total cobrado", "lucro",
                     "metodo recebimento")),
        ("custo", ("custo",)),
        ("preco_venda", ("valor venda", "valor de venda", "preco de venda", "preco venda", "venda", "valor")),
        ("metodo_pagamento", ("forma recebimento", "forma de recebimento", "forma de pagamento", "pagamento")),
        ("situacao", ("situacao", "status")),
        ("forma", ("tipo", "forma")),
        ("conexoes", ("conexoes", "conexao")),
        ("origem", ("origem",)),
        ("destino", ("destino",)),
        ("companhia", ("companhia", "cia aerea")),
        ("observacoes", ("observ", "obs")),
    ],
}

REGRAS.update(hist.REGRAS)

OBRIGATORIAS = {"pessoas": ("nome",), "contas": ("programa",), "fornecedores": ("nome",), "agencias": ("nome",),
                "emissoes": ("localizador",), **hist.OBRIGATORIAS}

NOMES_CAMPOS = {
    "perfil": "Perfil", "cpf": "CPF", "email": "E-mail", "telefone": "Telefone", "pix": "PIX",
    "classificacao": "Classificação", "consolidador": "Indicado por", "ativo": "Situação",
    "observacoes": "Observações", "nome": "Nome", "senha": "Senha", "login": "Login",
    "custo_total": "Custo total (R$)", "custo_milheiro": "Custo do milheiro (R$)", "reservado": "Reservado",
    "saldo": "Saldo", "numero": "Número", "programa": "Programa", "documento": "CPF/CNPJ",
    "dias_pagamento": "Prazo (dias)", "rg": "RG", "data_nascimento": "Nascimento", "cep": "CEP",
    "endereco": "Endereço", "numero_endereco": "Número", "complemento": "Complemento", "bairro": "Bairro",
    "cidade": "Cidade", "estado": "UF", "email_financeiro": "E-mail financeiro", "email_comercial": "E-mail comercial",
    "telefone2": "Telefone 2", "franquia": "Franquia", "tipo_negocio": "Tipo de negócio", "atividades": "Atividades",
    "razao_social": "Razão social", "data_fundacao": "Fundação", "site": "Site", "porte": "Porte",
    "consolidadora": "Consolidadora", "token": "Token", "email_programa": "E-mail no programa",
    "codigo_conta": "Código da conta",
    "emissor": "Emissor (quem emitiu)", "vendedores": "Vendedor (quem vendeu, no cliente final)",
    "vendedores2": "Vendedor 2 (segundo vendedor)", "agente": "Agente (quem pediu na agência)",
    "id_manager": "ID no Manager", "tipo_viagem": "Ida/volta", "data_volta": "Data da volta",
    "data_ida": "Data do voo", "data_emissao": "Data da emissão", "localizador": "Localizador",
    "cpf_passageiros": "CPF dos passageiros", "qtd_passageiros": "Qtd de passageiros", "passageiros": "Passageiros",
    "documento_agencia": "CPF/CNPJ da agência", "agencia": "Agência", "cpf_cliente": "CPF do cliente",
    "cliente": "Cliente", "cpf_titular": "CPF do titular da conta", "titular": "Titular da conta",
    "pontos": "Pontos", "taxa_embarque": "Taxa de embarque", "taxa_bagagem": "Taxa de bagagem",
    "taxa_cartao": "Taxa do cartão", "custo": "Custo", "preco_venda": "Valor de venda",
    "metodo_pagamento": "Forma de pagamento", "situacao": "Situação", "forma": "Tipo de emissão",
    "conexoes": "Conexões", "origem": "Origem", "destino": "Destino", "companhia": "Companhia",
}

# Colunas das planilhas modelo de cada tipo
MODELOS = {
    "pessoas": (["Nome", "CPF", "Telefone", "E-mail", "Chave PIX", "Perfil", "Classificação", "Indicado por",
                 "Situação", "Observações"],
                [["Ana Paula Souza", "529.982.247-25", "(85) 98888-7777", "ana@email.com", "52998224725",
                  "FIDELIZADO", "parceiro", "", "ATIVO", ""],
                 ["João Pereira", "", "(88) 99712-3344", "", "", "CLIENTE", "", "", "ATIVO", "comprou FOR-GRU"]]),
    "contas": (["Nome", "CPF", "Programa", "Número", "Login", "Senha", "Saldo", "Custo do milheiro", "Reservado",
                "Observações"],
               [["Ana Paula Souza", "529.982.247-25", "SMILES", "123456789", "52998224725", "senha-da-conta",
                 "45000", "17,50", "0", ""],
                ["Ana Paula Souza", "529.982.247-25", "LATAM_PASS", "", "", "", "12000", "", "", "sem custo informado"]]),
    "fornecedores": (["Nome", "CPF/CNPJ", "Telefone", "E-mail", "Chave PIX", "Prazo de pagamento (dias)",
                      "Observações"],
                     [["Balcão Milhas Nordeste", "12.345.678/0001-90", "(85) 99123-4567", "", "pix@balcao.com", "2", ""]]),
    "agencias": (["Agência", "Nome completo ou razão social", "CPF ou CNPJ", "Telefone 1", "Telefone 2",
                  "E-mail comercial", "E-mail financeiro", "Franquia", "Tipo de negócio", "Cidade", "Estado", "Status",
                  "Observação"],
                 [["Viaje Bem", "Viaje Bem Turismo LTDA", "11.222.333/0001-81", "(85) 3333-4444", "",
                   "contato@viajebem.com", "financeiro@viajebem.com", "", "B2B", "Fortaleza", "CE", "ATIVO", ""]]),
    "emissoes": (["ID emissão", "Data emissão", "Localizador", "Tipo", "Situação", "Origem", "Destino", "Data do voo",
                  "Data volta", "Passageiros", "CPF dos passageiros", "Agência", "Agente", "Cliente", "Programa",
                  "Conta (titular)", "CPF titular", "Pontos usados", "Valor venda (R$)", "Taxa embarque (R$)",
                  "Custo total (R$)", "Forma recebimento", "Emissor", "Vendedor", "Observação"],
                 # para agência só existe quem emitiu, e o "Agente" é quem pediu na agência; "Vendedor" é da venda
                 # para cliente final (sem agência)
                 [["12901", "05/06/2025 11:33", "UAQKYJ", "Programa próprio", "ATIVA", "GRU", "FOR", "31/07/2025", "",
                   "Maria Souza; José Souza", "529.982.247-25; 111.444.777-35", "Viaje Bem", "Carla Souza", "", "SMILES",
                   "Ana Paula Souza", "529.982.247-25", "35000", "1054,18", "62,88", "872,86", "PIX", "Amanda Santos",
                   "", ""],
                  ["12902", "06/06/2025 09:10", "BXK9PQ", "Programa próprio", "ATIVA", "FOR", "GRU", "12/08/2025", "",
                   "Carlos Lima", "111.444.777-35", "", "", "Carlos Lima", "SMILES", "Ana Paula Souza", "529.982.247-25",
                   "18000", "640,00", "31,44", "410,00", "PIX", "Amanda Santos", "Janny Vale", ""]]),
}

_NAO = {"nao", "n", "no", "false", "0", "inativo", "inativa", "bloqueado", "bloqueada", "desativado", "desativada",
        "excluido", "cancelado", "suspenso", "suspensa"}

MODELOS.update(hist.MODELOS)
for _campo, _nome in hist.NOMES_CAMPOS.items():
    NOMES_CAMPOS.setdefault(_campo, _nome)


@dataclass
class LinhaManager:
    numero: int
    destino: str = ""  # colaborador, cliente, conta, fornecedor
    acao: str = ""  # criar, atualizar, ignorar, erro
    dados: dict = field(default_factory=dict)
    mensagens: list[str] = field(default_factory=list)
    alvo_id: int | None = None  # registro já existente

    @property
    def valida(self) -> bool:
        return self.acao in ("criar", "atualizar")


# ---------------------------------------------------------------- leitura


def _mapear(cabecalhos: list[str], tipo: str) -> dict[str, int]:
    mapa: dict[str, int] = {}
    for indice, cab in enumerate(cabecalhos):
        norm = _normalizar(str(cab or ""))
        if not norm:
            continue
        for campo, chaves in REGRAS[tipo]:
            if any(_contem(norm, ch) for ch in chaves):
                mapa.setdefault(campo, indice)
                break
    return mapa


def _abas(conteudo: bytes, nome_arquivo: str) -> list[list[tuple[int, list]]]:
    """Linhas não vazias de cada aba (a aba aberta primeiro), com o número que têm no arquivo."""
    nome = nome_arquivo.lower()
    if nome.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook

        wb = load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
        ativa = wb.active or (wb.worksheets[0] if wb.worksheets else None)
        planilhas = ([ativa] if ativa is not None else []) + [ws for ws in wb.worksheets if ws is not ativa]
        abas = []
        for ws in planilhas:
            if getattr(ws, "iter_rows", None) is None:
                continue  # aba de gráfico
            linhas = [(n, list(r)) for n, r in enumerate(ws.iter_rows(values_only=True), start=1)
                      if any(_texto(c) for c in r)]
            if linhas:
                abas.append(linhas)
        wb.close()
        if not abas:
            raise ValueError("A planilha está vazia.")
        return abas
    return [_linhas_numeradas(conteudo, nome_arquivo)]


def _linhas_numeradas(conteudo: bytes, nome_arquivo: str) -> list[tuple[int, list]]:
    """Linhas não vazias com o número que têm no arquivo (para a conferência apontar a linha certa)."""
    nome = nome_arquivo.lower()
    if nome.endswith((".xlsx", ".xlsm")):
        return _abas(conteudo, nome_arquivo)[0]
    elif nome.endswith((".csv", ".txt")):
        texto = None
        for codificacao in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                texto = conteudo.decode(codificacao)
                break
            except UnicodeDecodeError:
                continue
        try:
            dialeto = csv.Sniffer().sniff(texto[:5000], delimiters=",;\t")
        except csv.Error:
            dialeto = csv.excel
        brutas = list(csv.reader(io.StringIO(texto), dialeto))
    else:
        raise ValueError("Formato não suportado. Envie um arquivo .xlsx (Excel/Google Planilhas) ou .csv.")
    linhas = [(n, l) for n, l in enumerate(brutas, start=1) if any(_texto(c) for c in l)]
    if not linhas:
        raise ValueError("A planilha está vazia.")
    return linhas


def ler(conteudo: bytes, nome_arquivo: str, tipo: str) -> tuple[list[str], dict[str, int], list[tuple[int, list]]]:
    """Lê a planilha e acha a linha de títulos: a que tiver mais colunas reconhecidas entre as 10 primeiras
    linhas de cada aba (vale a aba certa mesmo que o arquivo tenha sido salvo com outra aba aberta)."""
    melhor_aba, melhor, melhor_mapa = None, 0, {}
    for linhas in _abas(conteudo, nome_arquivo):
        for i, (_, linha) in enumerate(linhas[:10]):
            mapa = _mapear([_texto(c) for c in linha], tipo)
            if melhor_aba is None or len(mapa) > len(melhor_mapa):
                melhor_aba, melhor, melhor_mapa = linhas, i, mapa
    titulos = [_texto(c) for c in melhor_aba[melhor][1]]
    corpo = melhor_aba[melhor + 1:]
    _coluna_do_programa(titulos, melhor_mapa, corpo, tipo)
    return titulos, melhor_mapa, corpo


def _coluna_do_programa(titulos: list[str], mapa: dict[str, int], corpo: list[tuple[int, list]], tipo: str) -> None:
    """Mais de uma coluna pode ter título de programa ("Fidelidade" com o número da conta e "Programa" com o nome).
    Vale a que tem nomes: uma coluna só de números nunca é a do programa (se o título fala em fidelidade, é o número
    da conta)."""
    chaves = dict(REGRAS.get(tipo, [])).get("programa")
    if not chaves or "programa" not in mapa:
        return

    def com_letras(indice: int) -> float:
        valores = [_texto(linha[indice]) for _, linha in corpo[:300] if indice < len(linha) and _texto(linha[indice])]
        return sum(parece_programa(v) for v in valores) / len(valores) if valores else 0.0

    atual = mapa["programa"]
    if com_letras(atual) >= 0.5:
        return
    ocupadas = {i for campo, i in mapa.items() if campo != "programa"}
    candidatas = [i for i, cab in enumerate(titulos) if i != atual and i not in ocupadas
                  and any(_contem(_normalizar(cab or ""), ch) for ch in chaves)]
    melhor = max(candidatas, key=com_letras, default=None)
    if melhor is None or com_letras(melhor) < 0.5:
        return
    mapa["programa"] = melhor
    if "numero" not in mapa and "fidel" in _normalizar(titulos[atual] or "") and "numero" in dict(REGRAS[tipo]):
        mapa["numero"] = atual


def detectar_tipo(titulos: list[str], corpo: list[tuple[int, list]]) -> str | None:
    """Que lista do Manager é esta, pelos títulos (e pelo perfil FIDELIZADO/CLIENTE das pessoas)."""
    norm = [_normalizar(t or "") for t in titulos]
    historico = hist.detectar(norm)
    if historico:
        return historico

    def coluna(*chaves):
        return next((i for i, n in enumerate(norm) if any(_contem(n, ch) for ch in chaves)), None)

    i_perfil = coluna("perfil")
    if i_perfil is not None:
        valores = {_normalizar(_texto(linha[i_perfil])) for _, linha in corpo[:300] if i_perfil < len(linha)}
        if valores & {"fidelizado", "fidelizada", "cliente", "ambos"}:
            return "pessoas"
    if coluna("localizador", "pnr") is not None and coluna("origem", "destino", "data do voo") is not None:
        return "emissoes"
    if coluna("agencia") is not None:
        return "agencias"
    if coluna("programa") is not None and coluna("saldo", "login", "senha", "pontos", "milhas") is not None:
        return "contas"
    if coluna("fornecedor") is not None:
        return "fornecedores"
    return None


def ler_reconhecendo(conteudo: bytes, nome_arquivo: str, tipo: str):
    """Como ler(), mas troca o tipo quando a planilha é claramente de outra lista do Manager.
    Devolve (tipo, titulos, mapa, corpo, trocou)."""
    titulos, mapa, corpo = ler(conteudo, nome_arquivo, tipo)
    detectado = detectar_tipo(titulos, corpo)
    if detectado and detectado != tipo:
        titulos2, mapa2, corpo2 = ler(conteudo, nome_arquivo, detectado)
        if all(c in mapa2 for c in OBRIGATORIAS[detectado]):
            return detectado, titulos2, mapa2, corpo2, True
    return tipo, titulos, mapa, corpo, False


def _numero(valor) -> float | None:
    if valor is None or isinstance(valor, (datetime, date)):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = _texto(valor).lower().replace("r$", "").replace(" ", "")
    texto = re.sub(r"[^\d.,-]", "", texto)
    if not texto or texto in ("-", ".", ","):
        return None
    if "," in texto or re.fullmatch(r"-?\d{1,3}(\.\d{3})+", texto):
        texto = texto.replace(".", "").replace(",", ".")
    try:
        return float(texto)
    except ValueError:
        return None


def _chave_nome(nome: str) -> str:
    return " ".join(_normalizar(nome or "").split())


def _mesmo_nome(achado, documento: str | None, campo: str):
    """Cadastro achado pelo nome só vale se não tiver outro CPF/CNPJ (homônimos são pessoas diferentes)."""
    if achado is None:
        return None
    doc_existente = getattr(achado, campo, None)
    if documento and doc_existente and doc_existente != documento:
        return None
    return achado


def _mesmo_primeiro_nome(a: str | None, b: str | None) -> bool:
    """Telefone repetido só junta cadastros do mesmo primeiro nome (o telefone da agência às vezes é de vários)."""
    pa, pb = _chave_nome(a or "").split(), _chave_nome(b or "").split()
    return bool(pa and pb and pa[0] == pb[0])


def _sim(valor) -> bool:
    return _normalizar(_texto(valor)) in ("sim", "s", "yes", "true", "1", "x", "verdadeiro")


def _cep(valor) -> str | None:
    d = so_digitos(_texto(valor))[:8]
    return f"{d[:5]}-{d[5:]}" if len(d) == 8 else (d or None)


def _ler_endereco(celula, bruta) -> dict:
    return {"cep": _cep(celula(bruta, "cep")), "endereco": _texto(celula(bruta, "endereco"))[:200] or None,
            "numero_endereco": _texto(celula(bruta, "numero_endereco"))[:20] or None,
            "complemento": _texto(celula(bruta, "complemento"))[:80] or None,
            "bairro": _texto(celula(bruta, "bairro"))[:80] or None, "cidade": _texto(celula(bruta, "cidade"))[:80] or None,
            "estado": _texto(celula(bruta, "estado")).upper()[:2] or None}


def _ativo(valor) -> bool:
    texto = _normalizar(_texto(valor))
    return not (texto in _NAO or texto.startswith(("inativ", "bloque", "desativ", "suspen")))


# ---------------------------------------------------------------- conferência


def analisar(db: Session, tipo: str, mapa: dict[str, int], corpo: list[tuple[int, list]],
             perfil_padrao: str = "colaborador") -> list[LinhaManager]:
    if tipo not in TIPOS:
        raise ValueError("Tipo de planilha desconhecido.")
    if tipo == "emissoes":
        return _analisar_emissoes(db, mapa, corpo)
    if tipo in hist.TIPOS:
        return hist.analisar(db, tipo, mapa, corpo, LinhaManager, _data_hora, _data)

    def celula(linha, campo):
        i = mapa.get(campo)
        return linha[i] if i is not None and i < len(linha) else None

    itens: list[LinhaManager] = []
    vistos: dict[tuple, list[LinhaManager]] = {}
    colaboradores = db.scalars(select(Colaborador)).all()
    por_cpf = {c.cpf: c for c in colaboradores if c.cpf}
    por_nome = {_chave_nome(c.nome): c for c in colaboradores}
    programas = list(db.scalars(select(ProgramaMilhas.nome)))

    # cadastros que já existem, lidos uma vez só (a planilha pode ter milhares de linhas)
    def _indice(objetos, campo):
        indice = {}
        for o in objetos:
            chave = getattr(o, campo) if campo != "nome" else _chave_nome(o.nome)
            if chave:
                indice.setdefault(chave, o)
        return indice

    existentes: dict[str, dict] = {}
    if tipo == "pessoas":
        clientes = db.scalars(select(Cliente).order_by(Cliente.id)).all()
        por_telefone: dict[str, list] = {}
        for c in clientes:
            if c.telefone:
                por_telefone.setdefault(c.telefone, []).append(c)
        existentes = {"cli_tel": por_telefone, "cli_doc": _indice(clientes, "documento")}
    elif tipo == "agencias":
        agencias = db.scalars(select(Agencia).order_by(Agencia.id)).all()
        existentes = {"doc": _indice(agencias, "documento"), "nome": _indice(agencias, "nome"),
                      "franquias": {_chave_nome(f.nome) for f in db.scalars(select(Franquia))}}
    elif tipo == "fornecedores":
        fornecedores = db.scalars(select(Fornecedor).order_by(Fornecedor.id)).all()
        existentes = {"doc": _indice(fornecedores, "documento"), "nome": _indice(fornecedores, "nome")}

    for numero, bruta in corpo:
        if not any(_texto(c) for c in bruta):
            continue
        item = LinhaManager(numero=numero)
        d = item.dados

        if tipo == "pessoas":
            d["nome"] = ajustar_nome(" ".join(_texto(celula(bruta, "nome")).split()))
            d["cpf"] = so_digitos(_texto(celula(bruta, "cpf"))) or None
            tel = so_digitos(_texto(celula(bruta, "telefone")))
            d["telefone"] = normalizar_telefone(tel) if len(tel) >= 10 else None
            d["email"] = _texto(celula(bruta, "email")) or None
            d["pix"] = _texto(celula(bruta, "pix")) or None
            d["classificacao"] = _texto(celula(bruta, "classificacao")) or None
            d["consolidador"] = _texto(celula(bruta, "consolidador")) or None
            d["observacoes"] = _texto(celula(bruta, "observacoes")) or None
            d["ativo"] = _ativo(celula(bruta, "ativo")) if "ativo" in mapa else True
            d["rg"] = _texto(celula(bruta, "rg"))[:20] or None
            d["data_nascimento"] = _data(celula(bruta, "data_nascimento"))
            d.update(_ler_endereco(celula, bruta))
            perfil = _normalizar(_texto(celula(bruta, "perfil")))
            item.destino = ("cliente" if "client" in perfil else "colaborador" if perfil else perfil_padrao)
            if not d["nome"]:
                item.acao = "erro"
                item.mensagens.append("sem nome")
            elif d["cpf"] and len(d["cpf"]) not in (11, 14):
                item.mensagens.append(f"CPF “{_texto(celula(bruta, 'cpf'))}” com tamanho errado: ignorado")
                d["cpf"] = None
            if item.acao != "erro" and item.destino == "colaborador":
                chaves = [("col", "cpf", d["cpf"]), ("col", "nome", _chave_nome(d["nome"]))]
                existente = por_cpf.get(d["cpf"]) if d["cpf"] else None
                existente = existente or _mesmo_nome(por_nome.get(_chave_nome(d["nome"])), d["cpf"], "cpf")
            elif item.acao != "erro":
                if not d["telefone"]:
                    item.acao = "erro"
                    item.mensagens.append("cliente sem telefone (o cadastro de clientes precisa do WhatsApp)")
                chaves = [("cli", "doc", d["cpf"]), ("cli", "tel", d["telefone"])]
                existente = existentes["cli_doc"].get(d["cpf"]) if d["cpf"] else None
                if not existente and d["telefone"]:
                    existente = next((c for c in existentes["cli_tel"].get(d["telefone"], [])
                                      if _mesmo_primeiro_nome(c.nome, d["nome"])
                                      and not (c.documento and d["cpf"] and c.documento != d["cpf"])), None)

        elif tipo == "contas":
            d["nome"] = ajustar_nome(" ".join(_texto(celula(bruta, "nome")).split()))
            d["cpf"] = so_digitos(_texto(celula(bruta, "cpf"))) or None
            d["programa"] = nome_programa(_texto(celula(bruta, "programa")), programas)
            d["numero"] = _texto(celula(bruta, "numero")) or None
            d["login"] = _texto(celula(bruta, "login")) or None
            d["senha"] = _texto(celula(bruta, "senha")) or None
            saldo = _numero(celula(bruta, "saldo"))
            d["saldo"] = int(round(saldo)) if saldo else 0
            d["reservado"] = int(round(_numero(celula(bruta, "reservado")) or 0))
            total, milheiro = _numero(celula(bruta, "custo_total")), _numero(celula(bruta, "custo_milheiro"))
            if milheiro is not None and 0 < milheiro < 1:
                milheiro = round(milheiro * 1000, 4)  # veio o custo por milha
            d["custo_total"] = total if total and total > 0 else None
            d["custo_milheiro"] = milheiro if milheiro and milheiro > 0 else None
            d["observacoes"] = _texto(celula(bruta, "observacoes")) or None
            d["email_programa"] = _texto(celula(bruta, "email_programa"))[:160] or None
            d["codigo_conta"] = _texto(celula(bruta, "codigo_conta"))[:60] or None
            d["token"] = _texto(celula(bruta, "token")) or None
            item.destino = "conta"
            bruto_programa = _texto(celula(bruta, "programa")).strip()
            if not d["programa"]:
                item.acao = "erro"
                item.mensagens.append(f"o programa “{bruto_programa}” é só número: confira se a coluna Programa é a do nome"
                                      if bruto_programa else "sem programa")
            if not (d["nome"] or d["cpf"]):
                item.acao = "erro"
                item.mensagens.append("sem nome nem CPF do colaborador")
            if d["saldo"] < 0:
                item.mensagens.append("saldo negativo: entra como zero")
                d["saldo"] = 0
            col = (por_cpf.get(d["cpf"]) if d["cpf"] else None) or (
                _mesmo_nome(por_nome.get(_chave_nome(d["nome"])), d["cpf"], "cpf") if d["nome"] else None)
            d["colaborador_id"] = col.id if col else None
            if not col and item.acao != "erro":
                if not d["nome"]:
                    item.acao = "erro"
                    item.mensagens.append("colaborador não encontrado pelo CPF e a linha não tem nome para cadastrar")
                else:
                    item.mensagens.append("colaborador novo: será cadastrado")
            chaves = [("conta", "cpf", d["cpf"], d["programa"]),
                      ("conta", "nome", _chave_nome(d["nome"]), d["programa"]) if d["nome"] else None]
            existente = None
            if col and d["programa"]:
                existente = db.scalar(select(ContaPrograma).where(ContaPrograma.colaborador_id == col.id,
                                                                  ContaPrograma.programa == d["programa"]))
                if existente is None:
                    # uma importação antiga gravou um número (de outra coluna desta linha) no lugar do programa:
                    # importar a mesma planilha de novo acerta o programa dessa conta, sem criar outra
                    numeros = {v for v in (_texto(c).strip() for c in bruta) if v and not parece_programa(v)}
                    errada = db.scalar(select(ContaPrograma).where(ContaPrograma.colaborador_id == col.id,
                                                                   ContaPrograma.programa.in_(numeros))
                                       .limit(1)) if numeros else None
                    if errada is not None:
                        existente = errada
                        d["programa_antigo"] = errada.programa
                        item.mensagens.append(f"conta com “{errada.programa}” no lugar do programa: passa a ser "
                                              f"{d['programa']}")
            if existente:
                tem_movimento = db.scalar(select(Lancamento.id).where(Lancamento.conta_id == existente.id,
                                                                      Lancamento.status == "ativo").limit(1))
                if d["saldo"] and tem_movimento:
                    d["saldo_ignorado"] = True
                    if existente.saldo != d["saldo"]:
                        item.mensagens.append(
                            f"conta já tem lançamentos: saldo do sistema ({formatar_pontos(existente.saldo)}) mantido, "
                            f"planilha diz {formatar_pontos(d['saldo'])}")
            if d["programa"] and d["programa"] not in programas and item.acao != "erro":
                item.mensagens.append(f"programa “{d['programa']}” novo: será incluído em Programas e preços")
            if d["saldo"] and not (d["custo_total"] or d["custo_milheiro"]) and item.acao != "erro":
                item.mensagens.append("sem custo: o saldo entra sem custo (custo médio fica em branco)")

        elif tipo == "agencias":
            d["nome"] = " ".join(_texto(celula(bruta, "nome")).split())[:160]
            d["razao_social"] = " ".join(_texto(celula(bruta, "razao_social")).split())[:200] or None
            d["documento"] = so_digitos(_texto(celula(bruta, "documento"))) or None
            for campo in ("telefone", "telefone2"):
                tel = so_digitos(_texto(celula(bruta, campo)))
                d[campo] = normalizar_telefone(tel) if len(tel) >= 10 else None
            for campo in ("email_comercial", "email_financeiro", "site", "porte", "perfil", "observacoes", "atividades"):
                d[campo] = _texto(celula(bruta, campo)) or None
            d["franquia"] = " ".join(_texto(celula(bruta, "franquia")).split()) or None
            negocio = _texto(celula(bruta, "tipo_negocio")).upper()
            d["tipo_negocio"] = next((t for t in ("B2F", "B2C", "B2B") if t in negocio), None)
            d["consolidadora"] = _sim(celula(bruta, "consolidadora")) if "consolidadora" in mapa else None
            d["data_fundacao"] = _data(celula(bruta, "data_fundacao"))
            d["ativo"] = _ativo(celula(bruta, "ativo")) if "ativo" in mapa else True
            d.update(_ler_endereco(celula, bruta))
            item.destino = "agencia"
            if not d["nome"]:
                item.acao = "erro"
                item.mensagens.append("sem nome da agência")
            elif d["documento"] and len(d["documento"]) not in (11, 14):
                item.mensagens.append(f"CPF/CNPJ “{_texto(celula(bruta, 'documento'))}” com tamanho errado: ignorado")
                d["documento"] = None
            chaves = [("ag", "doc", d["documento"]), ("ag", "nome", _chave_nome(d["nome"]))]
            existente = existentes["doc"].get(d["documento"]) if d["documento"] else None
            if not existente and d["nome"]:
                existente = _mesmo_nome(existentes["nome"].get(_chave_nome(d["nome"])), d["documento"], "documento")
            if d["franquia"] and item.acao != "erro" and _chave_nome(d["franquia"]) not in existentes["franquias"]:
                item.mensagens.append(f"franquia “{d['franquia']}” nova: será cadastrada")

        else:  # fornecedores
            d["nome"] = " ".join(_texto(celula(bruta, "nome")).split())
            d["documento"] = so_digitos(_texto(celula(bruta, "documento"))) or None
            tel = so_digitos(_texto(celula(bruta, "telefone")))
            d["telefone"] = normalizar_telefone(tel) if len(tel) >= 10 else None
            d["email"] = _texto(celula(bruta, "email")) or None
            d["pix"] = _texto(celula(bruta, "pix")) or None
            dias = _numero(celula(bruta, "dias_pagamento"))
            d["dias_pagamento"] = int(dias) if dias is not None and dias >= 0 else None
            d["observacoes"] = _texto(celula(bruta, "observacoes")) or None
            item.destino = "fornecedor"
            if not d["nome"]:
                item.acao = "erro"
                item.mensagens.append("sem nome")
            chaves = [("forn", "doc", d["documento"]), ("forn", "nome", _chave_nome(d["nome"]))]
            existente = existentes["doc"].get(d["documento"]) if d["documento"] else None
            if not existente and d["nome"]:
                existente = _mesmo_nome(existentes["nome"].get(_chave_nome(d["nome"])), d["documento"], "documento")

        if item.acao != "erro":
            # a mesma pessoa/conta pode aparecer com e sem CPF: qualquer chave repetida conta
            chaves = [c for c in chaves if c and c[2]]
            doc = d.get("cpf") or d.get("documento")
            anterior = None
            for c in chaves:
                for outro in vistos.get(c, []):
                    doc_outro = outro.dados.get("cpf") or outro.dados.get("documento")
                    if c[1] in ("nome", "tel") and doc and doc_outro and doc != doc_outro:
                        continue  # homônimos (ou o mesmo telefone) com documentos diferentes são pessoas diferentes
                    if c[1] == "tel" and not _mesmo_primeiro_nome(d.get("nome"), outro.dados.get("nome")):
                        continue  # telefone da agência usado em vários clientes
                    anterior = outro
                    break
                if anterior:
                    break
            if anterior:
                item.acao = "ignorar"
                item.mensagens.append(f"repetida (igual à linha {anterior.numero})")
            else:
                for c in chaves:
                    vistos.setdefault(c, []).append(item)
                item.acao = "atualizar" if existente else "criar"
                item.alvo_id = existente.id if existente else None
        itens.append(item)
    return itens


# ---------------------------------------------------------------- emissões


def _data_hora(valor) -> datetime | None:
    if isinstance(valor, datetime):
        return valor
    if isinstance(valor, date):
        return datetime(valor.year, valor.month, valor.day)
    texto = _texto(valor)
    for formato in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(texto[:19], formato)
        except ValueError:
            continue
    dia = _data(valor)
    return datetime(dia.year, dia.month, dia.day) if dia else None


def _forma_emissao(texto: str, tem_programa: bool) -> str:
    t = _normalizar(texto)
    if "propri" in t:
        return "programa_proprio"
    if any(p in t for p in ("balcao", "fornecedor", "consolidad", "externa")):
        return "fornecedor"
    if any(p in t for p in ("companhia", "pagante", "tarifa")):
        return "pagante"
    return "programa_proprio" if tem_programa else "pagante"


def _metodo(texto: str) -> str | None:
    t = _normalizar(texto)
    if not t:
        return None
    if "pix" in t:
        return "PIX"
    if "boleto" in t:
        return "Boleto"
    if "debito" in t:
        return "Cartão de débito"
    if "credito" in t or "cartao" in t or "card" in t:
        return "Cartão de crédito"
    if "transf" in t or "ted" in t:
        return "Transferência"
    if "dinheiro" in t or "especie" in t:
        return "Dinheiro"
    if "fatur" in t:
        return "Faturado"
    return texto.strip()[:30]


def _lista(valor) -> list[str]:
    return [p.strip() for p in re.split(r"[;\n]", _texto(valor)) if p.strip()]


def _analisar_emissoes(db: Session, mapa: dict[str, int], corpo: list[tuple[int, list]]) -> list[LinhaManager]:
    """Emissões antigas (histórico). Tudo o que é preciso comparar é lido uma vez: a planilha tem milhares de linhas."""

    def celula(linha, campo):
        i = mapa.get(campo)
        return linha[i] if i is not None and i < len(linha) else None

    programas = list(db.scalars(select(ProgramaMilhas.nome)))
    contas_cpf: dict[tuple, int] = {}
    contas_nome: dict[tuple, int] = {}
    for conta_id, programa, cpf, nome in db.execute(
            select(ContaPrograma.id, ContaPrograma.programa, Colaborador.cpf, Colaborador.nome).join(Colaborador)):
        if cpf:
            contas_cpf.setdefault((cpf, programa), conta_id)
        contas_nome.setdefault((_chave_nome(nome), programa), conta_id)
    agencias = db.execute(select(Agencia.id, Agencia.nome, Agencia.documento, Agencia.tipo_negocio)).all()
    ag_doc = {a.documento: a for a in agencias if a.documento}
    ag_nome = {_chave_nome(a.nome): a for a in agencias}
    cli_doc = dict(db.execute(select(Cliente.documento, Cliente.id).where(Cliente.documento.is_not(None))).all())
    ja_manager: dict[int, int] = {}
    ja_localizador: dict[tuple, int] = {}
    for id_, id_manager, loc, quando in db.execute(
            select(Emissao.id, Emissao.id_manager, Emissao.localizador, Emissao.data_emissao)):
        if id_manager:
            ja_manager[id_manager] = id_
        elif loc and quando:
            ja_localizador.setdefault((loc, quando.date()), id_)

    equipe = list(db.execute(select(Usuario.id, Usuario.nome)))

    itens: list[LinhaManager] = []
    vistos: dict[tuple, int] = {}
    for numero, bruta in corpo:
        if not any(_texto(c) for c in bruta):
            continue
        item = LinhaManager(numero=numero, destino="emissao")
        d = item.dados
        id_m = _numero(celula(bruta, "id_manager"))
        d["id_manager"] = int(id_m) if id_m else None
        d["localizador"] = _texto(celula(bruta, "localizador")).upper().replace(" ", "")[:30] or None
        d["data_emissao"] = _data_hora(celula(bruta, "data_emissao"))
        d["origem"] = _texto(celula(bruta, "origem")).upper()[:3] or None
        d["destino"] = _texto(celula(bruta, "destino")).upper()[:3] or None
        d["data_ida"] = _data(celula(bruta, "data_ida"))
        d["data_volta"] = _data(celula(bruta, "data_volta"))
        d["tipo_viagem"] = "ida_volta" if d["data_volta"] else "ida"
        d["programa"] = nome_programa(_texto(celula(bruta, "programa")), programas)
        d["forma"] = _forma_emissao(_texto(celula(bruta, "forma")), bool(d["programa"]))
        d["status"] = "cancelada" if "cancel" in _normalizar(_texto(celula(bruta, "situacao"))) else "ativa"
        pontos = _numero(celula(bruta, "pontos"))
        d["pontos"] = int(round(abs(pontos))) if pontos else None
        for campo in ("preco_venda", "taxa_embarque", "taxa_bagagem", "taxa_cartao", "custo"):
            d[campo] = _numero(celula(bruta, campo))
        conexoes = _numero(celula(bruta, "conexoes"))
        d["conexoes"] = int(conexoes) if conexoes is not None else None
        d["companhia"] = _texto(celula(bruta, "companhia"))[:80] or None
        d["metodo_pagamento"] = _metodo(_texto(celula(bruta, "metodo_pagamento")))
        d["observacao"] = _texto(celula(bruta, "observacoes")) or None
        emissor = " ".join(_texto(celula(bruta, "emissor")).split())[:120]
        d["emissor_nome"] = emissor or None
        d["emissor_id"] = _usuario_do_emissor(emissor, equipe) if emissor else None
        nomes = _lista(celula(bruta, "passageiros"))
        cpfs = [so_digitos(c) for c in _lista(celula(bruta, "cpf_passageiros"))]
        d["passageiros"] = [(ajustar_nome(n)[:160], (cpfs[i] if i < len(cpfs) and len(cpfs[i]) == 11 else None))
                            for i, n in enumerate(nomes)]
        qtd = _numero(celula(bruta, "qtd_passageiros"))
        d["qtd_passageiros"] = len(d["passageiros"]) or (int(qtd) if qtd and qtd > 0 else 1)
        d["titular"] = ajustar_nome(" ".join(_texto(celula(bruta, "titular")).split())) or None
        d["cpf_titular"] = so_digitos(_texto(celula(bruta, "cpf_titular"))) or None
        d["cliente_nome"] = " ".join(_texto(celula(bruta, "cliente")).split())[:160] or None
        cpf_cli = so_digitos(_texto(celula(bruta, "cpf_cliente")))
        d["cliente_id"] = cli_doc.get(cpf_cli) if cpf_cli else None
        doc_ag = so_digitos(_texto(celula(bruta, "documento_agencia")))
        nome_ag = " ".join(_texto(celula(bruta, "agencia")).split())
        agencia = ag_doc.get(doc_ag) if doc_ag else None
        agencia = agencia or (ag_nome.get(_chave_nome(nome_ag)) if nome_ag else None)
        d["agencia_id"] = agencia.id if agencia else None
        d["agencia"] = agencia.nome if agencia else (nome_ag or None)
        # o agente só fica quando a emissão tem agência no MVO
        d["agente"] = (" ".join(_texto(celula(bruta, "agente")).split())[:120] or None) if agencia else None
        # dois tipos de emissão: para agência (B2B ou franquia) só existe quem emitiu; para cliente final (sem
        # agência, ou "agência" do tipo B2C) existe quem emitiu e quem vendeu
        para_agencia = (agencia.tipo_negocio or "B2B") != "B2C" if agencia else bool(nome_ag)
        d["venda_para"] = "agencia" if para_agencia else "cliente_final"
        # "Vendedor 1" e "Vendedor 2" do Manager (cada um pode ter mais de um nome): juntos, sem repetir
        vendeu = _nomes_de_pessoas("; ".join(_texto(celula(bruta, campo)) for campo in ("vendedores", "vendedores2")))
        d["vendedor"] = None if para_agencia else _campos_vendedor(vendeu, equipe, d["emissor_id"], d["emissor_nome"])
        if vendeu and para_agencia and _campos_vendedor(vendeu, equipe, d["emissor_id"], d["emissor_nome"]):
            item.mensagens.append(f"emissão para agência: o vendedor “{', '.join(vendeu)}” não entra (na agência só "
                                  "existe quem emitiu)")

        if not d["localizador"] and not (d["origem"] or d["destino"]):
            item.acao = "erro"
            item.mensagens.append("sem localizador nem trecho")
            itens.append(item)
            continue
        if d["data_emissao"] is None:
            item.acao = "erro"
            item.mensagens.append("sem data da emissão")
            itens.append(item)
            continue
        if d["data_emissao"].year < 2000:
            item.mensagens.append(f"data da emissão {d['data_emissao']:%d/%m/%Y} parece errada (confira no Manager)")

        d["conta_id"] = None
        if d["forma"] == "programa_proprio" and d["programa"]:
            conta = contas_cpf.get((d["cpf_titular"], d["programa"])) if d["cpf_titular"] else None
            conta = conta or (contas_nome.get((_chave_nome(d["titular"]), d["programa"])) if d["titular"] else None)
            if conta:
                d["conta_id"] = conta
            else:
                item.mensagens.append(f"conta de {d['titular'] or 'titular sem nome'} na {d['programa']} não está no MVO: "
                                      "a emissão entra sem a conta")
        if nome_ag and not agencia:
            item.mensagens.append(f"agência “{nome_ag}” não está no MVO: fica só o nome na observação")

        # com o ID do Manager, só o ID diz se é repetida (o mesmo localizador pode ter várias emissões no dia)
        if d["id_manager"]:
            chaves = [("id", d["id_manager"])]
        else:
            chaves = [("loc", d["localizador"], d["data_emissao"].date())] if d["localizador"] else []
        anterior = next((vistos[k] for k in chaves if k in vistos), None)
        if anterior:
            item.acao = "ignorar"
            item.mensagens.append(f"repetida (igual à linha {anterior})")
        else:
            for k in chaves:
                vistos[k] = numero
            existente = ja_manager.get(d["id_manager"]) if d["id_manager"] else None
            if existente is None and d["localizador"]:
                # registrada à mão no MVO: completa (uma vez só, mesmo que o Manager tenha várias no dia)
                existente = ja_localizador.pop((d["localizador"], d["data_emissao"].date()), None)
            item.acao = "atualizar" if existente else "criar"
            item.alvo_id = existente
        itens.append(item)
    return itens


def _nomes_de_pessoas(valor) -> list[str]:
    """Os nomes de uma célula com uma ou mais pessoas (separadas por ; , / | + ou linha), sem repetir."""
    nomes: dict[str, str] = {}
    for pedaco in re.split(r"[;\n,/|+]", _texto(valor)):
        # o Manager escreve o vendedor com o grupo de comissão depois de um traço ("Janny Vale - null")
        pedaco = re.sub(r"\s+-\s+(null|none|sem grupo|-)?\s*$", "", pedaco, flags=re.IGNORECASE)
        nome = " ".join(pedaco.split())[:120]
        if nome and _chave_nome(nome) not in ("", "-", "n a", "na", "nenhum", "sem vendedor"):
            nomes.setdefault(_chave_nome(nome), nome)
    return list(nomes.values())[:10]


def _campos_vendedor(nomes: list[str], equipe: list, emissor_id: int | None, emissor_nome: str | None) -> dict | None:
    """Os campos de "quem vendeu" da emissão a partir dos nomes do Manager; None quando não há vendedor à parte
    (ninguém, ou só a própria pessoa que emitiu: aí vale quem emitiu, como no registro feito no MVO).

    Os ids só entram quando todos os nomes são de usuários do MVO (a comissão segue os ids). Faltando algum, ficam
    os nomes: a comissão procura cada um pelo nome, e ligar_emissores completa os ids quando a pessoa ganhar acesso."""
    if not nomes:
        return None
    ids = [_usuario_do_emissor(n, equipe) for n in nomes]
    if len(nomes) == 1:
        mesmo_usuario = ids[0] is not None and ids[0] == emissor_id
        mesmo_nome = bool(emissor_nome) and _chave_nome(nomes[0]) == _chave_nome(emissor_nome)
        if mesmo_usuario or mesmo_nome:
            return None
    texto = ", ".join(nomes)
    if len(texto) > 120:
        texto = ", ".join((n.split() or ["?"])[0][:10] for n in nomes)
    todos = all(ids) and len(set(ids)) == len(ids)
    return {"vendedor_id": ids[0] if todos else None, "vendedor_nome": texto[:120],
            "vendedor_ids": ",".join(str(i) for i in ids) if todos else None}


def _usuario_do_emissor(nome: str, equipe: list) -> int | None:
    """Quem emitiu no Manager, entre os usuários do MVO (a regra fica em emissoes.usuario_do_nome)."""
    return usuario_do_nome(nome, equipe)


def _gravar_emissao(db: Session, item: LinhaManager, usuario: str | None) -> None:
    """Emissão do histórico: não lança pontos (o saldo importado das contas já descontou estas emissões)."""
    d = item.dados
    proprio = d["forma"] == "programa_proprio"
    observacao = d["observacao"]
    if d["agencia"] and not d["agencia_id"]:
        observacao = f"{observacao} · agência {d['agencia']}" if observacao else f"Agência {d['agencia']}"
    campos = {
        "id_manager": d["id_manager"], "data_emissao": d["data_emissao"], "forma": d["forma"],
        "conta_id": d["conta_id"], "programa": d["programa"], "companhia": d["companhia"],
        "localizador": d["localizador"], "origem": d["origem"], "destino": d["destino"],
        "tipo_viagem": d["tipo_viagem"], "data_ida": d["data_ida"], "data_volta": d["data_volta"],
        "qtd_passageiros": d["qtd_passageiros"], "pontos": d["pontos"], "preco_venda": d["preco_venda"],
        "taxa_embarque": d["taxa_embarque"], "taxa_bagagem": d["taxa_bagagem"], "taxa_cartao": d["taxa_cartao"],
        "custo_milhas": d["custo"] if proprio else None, "outros_custos": None if proprio else d["custo"],
        "cliente_id": d["cliente_id"], "cliente_nome": d["cliente_nome"], "agencia_id": d["agencia_id"],
        "agente": d.get("agente"),
        "metodo_pagamento": d["metodo_pagamento"], "conexoes": d["conexoes"], "observacao": observacao,
    }
    if item.acao == "criar":
        emissao = Emissao(status=d["status"], usuario=usuario, emissor_id=d.get("emissor_id"),
                          emissor_nome=d.get("emissor_nome") or "Manager", **(d.get("vendedor") or {}), **campos)
        emissao.passageiros = [EmissaoPassageiro(nome=n, cpf=c) for n, c in d["passageiros"]]
        db.add(emissao)
        return
    emissao = db.get(Emissao, item.alvo_id)
    _preencher(emissao, campos, tuple(campos), sobrescrever=False)
    # quem emitiu: as emissões trazidas antes ficaram como "Manager"; um emissor posto à mão no MVO não muda
    if d.get("emissor_nome") and emissao.emissor_id is None and emissao.emissor_nome in (None, "", "Manager"):
        emissao.emissor_id, emissao.emissor_nome = d.get("emissor_id"), d["emissor_nome"]
    # quem vendeu (só no cliente final): completa a emissão que ainda não tem vendedor; o que foi marcado no MVO fica
    sem_vendedor = not (emissao.vendedor_nome or emissao.vendedor_ids or emissao.vendedor_id)
    if d.get("vendedor") and sem_vendedor and not _para_agencia(db, emissao.agencia_id):
        for campo, valor in d["vendedor"].items():
            setattr(emissao, campo, valor)
    if not emissao.passageiros and d["passageiros"]:
        emissao.passageiros = [EmissaoPassageiro(nome=n, cpf=c) for n, c in d["passageiros"]]


def _para_agencia(db: Session, agencia_id: int | None) -> bool:
    """A emissão é para agência (B2B) ou franquia (B2F)? Nela só existe quem emitiu."""
    agencia = db.get(Agencia, agencia_id) if agencia_id else None
    return agencia is not None and (agencia.tipo_negocio or "B2B") != "B2C"


# ---------------------------------------------------------------- gravação


def _preencher(obj, dados: dict, campos: tuple[str, ...], sobrescrever: bool) -> None:
    """Copia os campos; em registros existentes, só preenche o que está vazio (não apaga nada)."""
    for campo in campos:
        valor = dados.get(campo)
        if valor in (None, ""):
            continue
        if sobrescrever or getattr(obj, campo) in (None, ""):
            setattr(obj, campo, valor)


def aplicar(db: Session, tipo: str, itens: list[LinhaManager], usuario: str | None = None,
            com_senhas: bool = True) -> dict:
    resumo = {"criados": 0, "atualizados": 0, "ignorados": 0, "erros": 0, "colaboradores": 0, "clientes": 0,
              "contas": 0, "fornecedores": 0, "agencias": 0, "pontos": 0, "emissoes": 0}
    programas = set(db.scalars(select(ProgramaMilhas.nome)))
    for item in itens:
        if item.acao == "erro":
            resumo["erros"] += 1
            continue
        if item.acao == "ignorar":
            resumo["ignorados"] += 1
            continue
        d = item.dados
        novo = item.acao == "criar"
        if item.destino == "emissao":
            _gravar_emissao(db, item, usuario)
            resumo["emissoes"] += 1
        elif item.destino in hist.TIPOS:
            hist.gravar(db, item, usuario)
            resumo[item.destino] = resumo.get(item.destino, 0) + 1
        elif item.destino == "colaborador":
            col = Colaborador() if novo else db.get(Colaborador, item.alvo_id)
            _preencher(col, dict(d, numero=d.get("numero_endereco")),
                       ("nome", "cpf", "telefone", "email", "pix", "classificacao", "consolidador", "observacoes", "rg",
                        "data_nascimento", "cep", "endereco", "numero", "complemento", "bairro", "cidade", "estado"),
                       sobrescrever=novo)
            if novo:
                col.ativo = d.get("ativo", True)
                db.add(col)
            resumo["colaboradores"] += 1
        elif item.destino == "cliente":
            cli = Cliente(consentimento=False) if novo else db.get(Cliente, item.alvo_id)
            dados_cli = dict(d, documento=d.get("cpf"))
            _preencher(cli, dados_cli, ("nome", "telefone", "email", "documento", "observacoes", "data_nascimento",
                                        "classificacao"), sobrescrever=novo)
            if novo:
                cli.ativo = d.get("ativo", True)
                db.add(cli)
            resumo["clientes"] += 1
        elif item.destino == "agencia":
            ag = Agencia() if novo else db.get(Agencia, item.alvo_id)
            dados_ag = dict(d, numero=d.get("numero_endereco"))
            if d.get("franquia"):
                franquia = next((f for f in db.scalars(select(Franquia))
                                 if _chave_nome(f.nome) == _chave_nome(d["franquia"])), None)
                if franquia is None:
                    franquia = Franquia(nome=d["franquia"])
                    db.add(franquia)
                    db.flush()
                dados_ag["franquia_id"] = franquia.id
                dados_ag["tipo_negocio"] = d.get("tipo_negocio") or "B2F"
            _preencher(ag, dados_ag, ("nome", "razao_social", "documento", "telefone", "telefone2", "email_comercial",
                                      "email_financeiro", "site", "porte", "perfil", "observacoes", "atividades",
                                      "franquia_id", "tipo_negocio", "consolidadora", "data_fundacao", "cep", "endereco",
                                      "numero", "complemento", "bairro", "cidade", "estado"), sobrescrever=novo)
            if novo:
                ag.ativo = d.get("ativo", True)
                ag.tipo_negocio = ag.tipo_negocio or "B2B"
                db.add(ag)
            resumo["agencias"] += 1
        elif item.destino == "fornecedor":
            forn = Fornecedor() if novo else db.get(Fornecedor, item.alvo_id)
            _preencher(forn, d, ("nome", "documento", "telefone", "email", "pix", "dias_pagamento", "observacoes"),
                       sobrescrever=novo)
            if novo:
                db.add(forn)
            resumo["fornecedores"] += 1
        else:  # conta
            col = db.get(Colaborador, d["colaborador_id"]) if d.get("colaborador_id") else None
            if col is None:
                col = db.scalar(select(Colaborador).where(Colaborador.cpf == d["cpf"])) if d.get("cpf") else None
                if col is None and d.get("nome"):
                    col = _mesmo_nome(next((c for c in db.scalars(select(Colaborador))
                                            if _chave_nome(c.nome) == _chave_nome(d["nome"])), None), d.get("cpf"), "cpf")
            if col is None:
                col = Colaborador(nome=d["nome"], cpf=d.get("cpf") if d.get("cpf") and len(d["cpf"]) == 11 else None)
                db.add(col)
                db.flush()
                resumo["colaboradores"] += 1
            if d["programa"] not in programas:
                db.add(ProgramaMilhas(nome=d["programa"], personalizado=True))
                programas.add(d["programa"])
            conta = None if novo else db.get(ContaPrograma, item.alvo_id)
            if conta is None:
                conta = db.scalar(select(ContaPrograma).where(ContaPrograma.colaborador_id == col.id,
                                                              ContaPrograma.programa == d["programa"]))
            if conta is None:
                conta = ContaPrograma(colaborador_id=col.id, programa=d["programa"])
                db.add(conta)
                db.flush()
            if d.get("programa_antigo") and conta.programa == d["programa_antigo"]:
                corrigir_programa_da_conta(db, conta, d["programa"])
            _preencher(conta, d, ("numero", "observacoes", "email_programa", "codigo_conta"), sobrescrever=novo)
            if com_senhas and d.get("token"):
                conta.token_cripto = cifrar(d["token"])
            if d.get("reservado"):
                conta.saldo_reservado = d["reservado"]
            if com_senhas and d.get("login"):
                conta.login_cripto = cifrar(d["login"])
            if com_senhas and d.get("senha"):
                conta.senha_cripto = cifrar(d["senha"])
            if d.get("saldo") and not d.get("saldo_ignorado"):
                valor = d.get("custo_total")
                lancar(db, conta, "saldo_inicial", d["saldo"],
                       valor=valor if valor is not None else (None if d.get("custo_milheiro") else 0.0),
                       preco_milheiro=d.get("custo_milheiro"), observacao="Saldo importado do Manager",
                       usuario=usuario)
                resumo["pontos"] += d["saldo"]
            resumo["contas"] += 1
        resumo["criados" if novo else "atualizados"] += 1
    db.flush()
    if tipo == "contas":
        limpar_programas_numero(db)
    return resumo


def corrigir_programa_da_conta(db: Session, conta: ContaPrograma, programa: str) -> None:
    """A conta estava com um número no lugar do programa: passa para o programa certo, e as emissões e compras
    que usaram a conta acompanham."""
    antigo = conta.programa
    conta.programa = programa
    for modelo in (Emissao, CompraExterna):
        for registro in db.scalars(select(modelo).where(modelo.conta_id == conta.id, modelo.programa == antigo)):
            registro.programa = programa



def planilha_modelo(tipo: str) -> bytes:
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    titulos, exemplos = MODELOS[tipo]
    wb = Workbook()
    ws = wb.active
    ws.title = TIPOS[tipo][:30]
    ws.append(titulos)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1B468F")
    for linha in exemplos:
        ws.append(linha)
    for coluna in ws.columns:
        ws.column_dimensions[coluna[0].column_letter].width = max(14, min(32, max(len(str(c.value or "")) for c in coluna) + 2))
    saida = io.BytesIO()
    wb.save(saida)
    return saida.getvalue()
