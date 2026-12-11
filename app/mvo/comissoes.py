"""Comissão de quem vende: as emissões do mês separadas por vendedor e o valor da comissão de cada um.

A comissão é só de quem vendeu. Venda feita por mais de uma pessoa é dividida em partes iguais entre elas, e cada
uma recebe pela própria regra sobre a sua parte. Emissão sem vendedor informado conta para quem emitiu (quem emite
sem indicar outro vendedor é quem vendeu), então as emissões antigas continuam como estavam.
"""
import io
from dataclasses import dataclass, field
from datetime import date, datetime, time

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..models import Usuario
from ..models_mvo import ContaPrograma, Emissao
from .emissoes import usuario_do_nome

BASES = {"lucro": "sobre o lucro", "venda": "sobre a venda", "total": "sobre o valor total", "passagem": "por passagem"}
# como cada regra aparece na escolha da tela; em "por passagem" o número é um valor em R$ (não %)
OPCOES_BASE = {"lucro": "% do lucro", "venda": "% da venda (sem taxas)", "total": "% do valor total (com taxas)",
               "passagem": "R$ por passagem vendida"}


def descrever_regra(valor: float | None, base: str) -> str:
    if not valor:
        return ""
    numero = f"{valor:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    if base == "passagem":
        return "R$ " + f"{valor:.2f}".replace(".", ",") + " por passagem"
    return f"{numero}% {BASES.get(base, base)}"
MESES = ["", "janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
         "novembro", "dezembro"]


def ler_mes(texto: str | None, hoje: date | None = None) -> tuple[int, int]:
    """'2026-10' -> (2026, 10). Vazio ou inválido: mês atual."""
    hoje = hoje or date.today()
    try:
        ano, mes = (int(p) for p in (texto or "").split("-")[:2])
        if 2000 <= ano <= 2100 and 1 <= mes <= 12:
            return ano, mes
    except ValueError:
        pass
    return hoje.year, hoje.month


def intervalo_do_mes(ano: int, mes: int) -> tuple[datetime, datetime]:
    inicio = datetime.combine(date(ano, mes, 1), time.min)
    fim = datetime.combine(date(ano + (mes == 12), mes % 12 + 1, 1), time.min)
    return inicio, fim


def nome_do_mes(ano: int, mes: int) -> str:
    return f"{MESES[mes]} de {ano}"


def mes_vizinho(ano: int, mes: int, passo: int) -> str:
    indice = ano * 12 + (mes - 1) + passo
    return f"{indice // 12:04d}-{indice % 12 + 1:02d}"


def _numero(valor: float):
    """Inteiro quando a conta dá um número redondo (3 passageiros); senão duas casas (1,5 passageiro)."""
    return int(round(valor)) if abs(valor - round(valor)) < 1e-9 else round(valor, 2)


@dataclass
class Parte:
    """A parte de uma emissão que cabe a um vendedor (inteira, ou 1/N quando N pessoas venderam juntas)."""
    emissao: Emissao
    divisores: int = 1                 # quantas pessoas venderam
    com: tuple[str, ...] = ()          # os outros vendedores da mesma emissão

    @property
    def fracao(self) -> float:
        return 1 / max(self.divisores, 1)

    @property
    def dividida(self) -> bool:
        return self.divisores > 1

    @property
    def rotulo(self) -> str:
        return f"1/{self.divisores}" if self.dividida else "inteira"

    @property
    def percentual(self):
        return _numero(round(self.fracao * 100, 2))

    def _de(self, valor: float | None) -> float | None:
        return None if valor is None else round(valor * self.fracao, 2)

    @property
    def venda(self) -> float | None:
        return self._de(self.emissao.preco_venda)

    @property
    def lucro(self) -> float | None:
        return self._de(self.emissao.lucro)

    @property
    def custo(self) -> float | None:
        return self._de(self.emissao.custo)

    @property
    def taxas(self) -> float:
        return round(((self.emissao.taxa_embarque or 0) + (self.emissao.taxa_bagagem or 0)) * self.fracao, 2)

    @property
    def passageiros(self):
        return _numero((self.emissao.qtd_passageiros or 0) * self.fracao)

    @property
    def pontos(self) -> int:
        return round((self.emissao.pontos or 0) * self.fracao)


@dataclass
class LinhaComissao:
    """Um vendedor no mês: as partes das emissões que ele vendeu e a comissão pela regra dele."""
    chave: str
    vendedor_id: int | None
    vendedor_nome: str
    partes: list[Parte] = field(default_factory=list)
    pct: float | None = None
    base: str = "lucro"

    def _soma(self, valor) -> float:
        """Soma de um valor das emissões, cada uma pesada pela parte que cabe a este vendedor."""
        return sum((valor(p.emissao) or 0) * p.fracao for p in self.partes)

    @property
    def emissoes(self) -> list[Emissao]:
        return [p.emissao for p in self.partes]

    @property
    def quantidade(self) -> int:
        """Emissões em que a pessoa vendeu (sozinha ou junto com outras)."""
        return len(self.partes)

    @property
    def divididas(self) -> int:
        return sum(1 for p in self.partes if p.dividida)

    @property
    def passageiros(self):
        return _numero(self._soma(lambda e: e.qtd_passageiros))

    @property
    def pontos(self) -> int:
        return round(self._soma(lambda e: e.pontos if e.forma == "programa_proprio" else 0))

    @property
    def vendido(self) -> float:
        return round(self._soma(lambda e: e.preco_venda), 2)

    @property
    def custo(self) -> float:
        return round(self._soma(lambda e: e.custo), 2)

    @property
    def lucro(self) -> float:
        return round(self._soma(lambda e: e.lucro), 2)

    @property
    def sem_venda(self) -> int:
        return sum(1 for e in self.emissoes if e.preco_venda is None)

    @property
    def total(self) -> float:
        """Valor todo cobrado do cliente (passagem + taxas), na parte deste vendedor."""
        return round(self._soma(lambda e: e.total), 2)

    @property
    def valor_base(self) -> float:
        return {"venda": self.vendido, "total": self.total, "passagem": self.passageiros}.get(self.base, self.lucro)

    @property
    def regra(self) -> str:
        return descrever_regra(self.pct, self.base)

    @property
    def comissao(self) -> float | None:
        if not self.pct:
            return None
        if self.base == "passagem":   # valor fixo em R$ para cada passagem (cada passageiro emitido)
            return round(self._soma(lambda e: e.qtd_passageiros) * self.pct, 2)
        return round(max(self.valor_base, 0) * self.pct / 100, 2)

    @property
    def filtro(self) -> str:
        """Valor do filtro "vendedor" da lista de emissões que mostra as emissões desta linha."""
        if self.vendedor_id:
            return str(self.vendedor_id)
        return "-" if self.chave == "-" else "n:" + self.vendedor_nome


def vendedores_da_emissao(e: Emissao, usuarios: dict, memo: dict | None = None) -> list[tuple[str, int | None, str]]:
    """(chave, id do usuário, nome) de quem vendeu a emissão. Sem vendedor informado, quem emitiu é quem vendeu.

    Nome gravado sem usuário (emissão do Manager, acesso excluído e criado de novo) é procurado entre os usuários
    pela mesma regra do importador (emissoes.usuario_do_nome): a pessoa que tem acesso fica numa linha só, com a
    regra de comissão dela, e não numa linha à parte de "pessoa sem acesso ao sistema"."""
    memo = memo if memo is not None else {}
    # emissão para agência: só existe quem emitiu, e é dele a venda. Vendedor é coisa da venda para cliente final
    para_agencia = e.de_agencia
    nomes = [] if para_agencia else [n.strip() for n in (e.vendedor_nome or "").split(",")]
    achados: list[tuple[str, int | None, str]] = []

    def pelo_nome(nome: str):
        chave = nome.strip().lower()
        if chave not in memo:
            memo[chave] = usuario_do_nome(nome, [(u.id, u.nome) for u in usuarios.values()])
        u = usuarios.get(memo[chave]) if memo[chave] else None
        return (f"u{u.id}", u.id, u.nome) if u else ("n" + chave, None, nome.strip())

    ids = [] if para_agencia else e.ids_vendedores
    for i, numero in enumerate(ids):
        if numero in usuarios:
            achados.append((f"u{numero}", numero, usuarios[numero].nome))
        elif i < len(nomes) and nomes[i]:      # usuário apagado depois: fica o nome gravado na emissão
            achados.append(pelo_nome(nomes[i]))
    if not ids:
        achados = [pelo_nome(n) for n in nomes if n]
    if not achados:                            # agência, ou ninguém marcado em "Quem vendeu": vale quem emitiu
        if e.emissor_id and e.emissor_id in usuarios:
            achados = [(f"u{e.emissor_id}", e.emissor_id, usuarios[e.emissor_id].nome)]
        elif e.emissor_nome and e.emissor_nome.strip():
            achados = [pelo_nome(e.emissor_nome)]
        else:
            achados = [("-", None, "Sem vendedor informado")]
    unicos: dict[str, tuple[str, int | None, str]] = {}
    for item in achados:
        unicos.setdefault(item[0], item)
    return list(unicos.values())


def linhas_por_vendedor(emissoes, usuarios: dict) -> list[LinhaComissao]:
    """Separa as emissões por quem vendeu; a que tem mais de um vendedor entra em cada um, em partes iguais."""
    linhas: dict[str, LinhaComissao] = {}
    memo: dict = {}
    for e in emissoes:
        vendedores = vendedores_da_emissao(e, usuarios, memo)
        for chave, numero, nome in vendedores:
            linha = linhas.get(chave)
            if linha is None:
                u = usuarios.get(numero) if numero else None
                linha = LinhaComissao(chave, u.id if u else None, nome, pct=u.comissao_pct if u else None,
                                      base=(u.comissao_base if u and u.comissao_base in BASES else "lucro"))
                linhas[chave] = linha
            linha.partes.append(Parte(e, len(vendedores), tuple(n for c, _, n in vendedores if c != chave)))
    return sorted(linhas.values(), key=lambda l: (l.chave == "-", -l.vendido, l.vendedor_nome))


def emissoes_entre(db: Session, inicio: datetime, fim: datetime, completas: bool = True) -> list[Emissao]:
    """Emissões válidas com data de emissão em [inicio, fim). `completas` já traz a conta, o titular e os
    passageiros (telas e planilhas); sem isso vêm só os valores, que é o que as somas e a barra da meta usam."""
    consulta = (select(Emissao).where(Emissao.status == "ativa", Emissao.data_emissao >= inicio, Emissao.data_emissao < fim)
                .order_by(Emissao.data_emissao, Emissao.id))
    consulta = consulta.options(selectinload(Emissao.agencia))   # agência ou cliente final decide quem vendeu
    if completas:
        consulta = consulta.options(selectinload(Emissao.conta).selectinload(ContaPrograma.colaborador),
                                    selectinload(Emissao.passageiros))
    return list(db.scalars(consulta))


def usuarios_por_id(db: Session) -> dict:
    return {u.id: u for u in db.scalars(select(Usuario))}


def comissoes_do_mes(db: Session, ano: int, mes: int, vendedor_id: int | None = None) -> list[LinhaComissao]:
    inicio, fim = intervalo_do_mes(ano, mes)
    linhas = linhas_por_vendedor(emissoes_entre(db, inicio, fim), usuarios_por_id(db))
    return [l for l in linhas if l.vendedor_id == vendedor_id] if vendedor_id else linhas


def totais(linhas: list[LinhaComissao]) -> dict:
    """Totais do mês contando cada emissão uma vez só (mesmo a que foi dividida entre vendedores)."""
    unicas = list({id(p.emissao): p.emissao for l in linhas for p in l.partes}.values())
    divididas = {id(p.emissao) for l in linhas for p in l.partes if p.dividida}
    return {
        "emissoes": len(unicas),
        "passageiros": sum(e.qtd_passageiros or 0 for e in unicas),
        "vendido": round(sum(e.preco_venda or 0 for e in unicas), 2),
        "lucro": round(sum(e.lucro or 0 for e in unicas if e.lucro is not None), 2),
        "comissao": round(sum(l.comissao or 0 for l in linhas), 2),
        "divididas": len(divididas),
    }


# ---------------------------------------------------------------- quem emitiu


@dataclass
class LinhaEmissor:
    """Uma pessoa e as emissões que ela emitiu no período (inteiras: emitir não se divide)."""
    chave: str
    usuario_id: int | None
    nome: str
    emissoes: list[Emissao] = field(default_factory=list)

    @property
    def quantidade(self) -> int:
        return len(self.emissoes)

    @property
    def passageiros(self) -> int:
        return sum(e.qtd_passageiros or 0 for e in self.emissoes)

    @property
    def pontos(self) -> int:
        return sum(e.pontos or 0 for e in self.emissoes if e.forma == "programa_proprio")

    @property
    def vendido(self) -> float:
        return round(sum(e.preco_venda or 0 for e in self.emissoes), 2)

    @property
    def lucro(self) -> float:
        return round(sum(e.lucro or 0 for e in self.emissoes if e.lucro is not None), 2)

    @property
    def filtro(self) -> str:
        """Valor do filtro "emissor" da lista de emissões que mostra as emissões desta linha."""
        if self.usuario_id:
            return str(self.usuario_id)
        return "-" if self.chave == "-" else "n:" + self.nome


def linhas_por_emissor(emissoes, usuarios: dict) -> list[LinhaEmissor]:
    """Separa as emissões por quem emitiu. Nome sem usuário é procurado na equipe pela regra de sempre
    (emissoes.usuario_do_nome), para a pessoa que tem acesso ficar numa linha só."""
    linhas: dict[str, LinhaEmissor] = {}
    memo: dict = {}
    equipe = [(u.id, u.nome) for u in usuarios.values()]
    for e in emissoes:
        nome = (e.emissor_nome or "").strip()
        numero = e.emissor_id if e.emissor_id in usuarios else None
        if numero is None and nome:
            if nome.lower() not in memo:
                memo[nome.lower()] = usuario_do_nome(nome, equipe)
            numero = memo[nome.lower()]
        if numero:
            chave, rotulo = f"u{numero}", usuarios[numero].nome
        elif nome:
            chave, rotulo = "n" + nome.lower(), nome
        else:
            chave, rotulo = "-", "Sem emissor informado"
        linha = linhas.get(chave)
        if linha is None:
            linha = linhas[chave] = LinhaEmissor(chave, numero, rotulo)
        linha.emissoes.append(e)
    return sorted(linhas.values(), key=lambda l: (l.chave == "-", -l.quantidade, l.nome))


# ---------------------------------------------------------------- metas

# o que a meta mede. Em reais: a parte da pessoa no que ela vendeu (a mesma conta da comissão).
# Em emissões: quantas ela emitiu
METAS = {"vendido": "R$ vendidos", "lucro": "R$ de lucro", "emissoes": "emissões feitas"}
OPCOES_META = {"vendido": "R$ vendidos", "lucro": "R$ de lucro", "emissoes": "emissões feitas"}


@dataclass
class Meta:
    """A meta do mês de uma pessoa e quanto ela já fez."""
    tipo: str
    alvo: float
    feito: float

    @property
    def em_reais(self) -> bool:
        return self.tipo != "emissoes"

    @property
    def pct(self) -> float:
        return round(self.feito / self.alvo * 100, 1) if self.alvo else 0.0

    @property
    def barra(self) -> float:
        """Largura da barra (0 a 100): passar da meta não estoura o trilho."""
        return max(0.0, min(self.pct, 100.0))

    @property
    def batida(self) -> bool:
        return self.feito >= self.alvo

    @property
    def falta(self) -> float:
        return round(max(self.alvo - self.feito, 0), 2)

    @property
    def passou(self) -> float:
        return round(max(self.feito - self.alvo, 0), 2)

    @property
    def nome(self) -> str:
        return METAS.get(self.tipo, METAS["vendido"])

    @property
    def unidade(self) -> str:
        """Como a meta se lê depois do número: "R$ 30.000 vendidos", "40 emissões"."""
        return {"vendido": "vendidos", "lucro": "de lucro", "emissoes": "emissões"}.get(self.tipo, "vendidos")


def meta_de(u, linha: LinhaComissao | None, emitidas: int = 0) -> Meta | None:
    """A meta de um usuário com o que ele fez: `linha` é a linha dele nas vendas, `emitidas` quantas emitiu."""
    if u is None or not u.meta_valor or u.meta_valor <= 0:
        return None
    tipo = u.meta_tipo if u.meta_tipo in METAS else "vendido"
    feito = {"vendido": linha.vendido if linha else 0.0, "lucro": linha.lucro if linha else 0.0,
             "emissoes": float(emitidas)}[tipo]
    return Meta(tipo, float(u.meta_valor), feito)


def metas_da_equipe(usuarios: dict, vendas: list[LinhaComissao], emitidas: list[LinhaEmissor]) -> dict:
    """{id do usuário: Meta} de quem tem meta definida."""
    por_venda = {l.vendedor_id: l for l in vendas if l.vendedor_id}
    por_emissao = {l.usuario_id: l.quantidade for l in emitidas if l.usuario_id}
    metas = {}
    for u in usuarios.values():
        meta = meta_de(u, por_venda.get(u.id), por_emissao.get(u.id, 0))
        if meta:
            metas[u.id] = meta
    return metas


def meta_do_usuario(db: Session, usuario, ano: int | None = None, mes: int | None = None) -> Meta | None:
    """A meta do mês de uma pessoa e quanto ela já fez (a barra do Início, de Emissões e de Comissões).
    Sem meta definida, nem consulta o banco."""
    if usuario is None or not getattr(usuario, "meta_valor", None) or usuario.meta_valor <= 0:
        return None
    hoje = date.today()
    inicio, fim = intervalo_do_mes(ano or hoje.year, mes or hoje.month)
    emissoes = emissoes_entre(db, inicio, fim, completas=False)
    usuarios = usuarios_por_id(db)
    linha = next((l for l in linhas_por_vendedor(emissoes, usuarios) if l.vendedor_id == usuario.id), None)
    emitidas = next((l.quantidade for l in linhas_por_emissor(emissoes, usuarios) if l.usuario_id == usuario.id), 0)
    return meta_de(usuario, linha, emitidas)


def dias_ate_o_fim(ano: int, mes: int) -> int | None:
    """Dias que faltam no mês, contando hoje; None se não for o mês corrente."""
    hoje = date.today()
    if (ano, mes) != (hoje.year, hoje.month):
        return None
    proximo = date(ano + mes // 12, mes % 12 + 1, 1)
    return (proximo - hoje).days


# ---------------------------------------------------------------- as emissões de uma pessoa


@dataclass
class MinhaEmissao:
    """Uma emissão vista por uma pessoa: o que ela fez nela (vendeu, emitiu ou os dois) e a parte dela na venda."""
    emissao: Emissao
    parte: Parte | None = None     # vendeu: a parte dela (inteira ou 1/N)
    emitiu: bool = False

    @property
    def papel(self) -> str:
        if self.emissao.de_agencia:        # para agência só existe quem emitiu
            return "emitiu para agência"
        if self.parte and self.emitiu:
            return "vendeu e emitiu"
        return "vendeu" if self.parte else "emitiu"


def emissoes_da_pessoa(linha: LinhaComissao | None, emitidas: LinhaEmissor | None) -> list[MinhaEmissao]:
    """As emissões em que a pessoa vendeu ou emitiu, da mais nova para a mais antiga."""
    itens: dict[int, MinhaEmissao] = {}
    for p in (linha.partes if linha else []):
        itens[id(p.emissao)] = MinhaEmissao(p.emissao, parte=p)
    for e in (emitidas.emissoes if emitidas else []):
        item = itens.get(id(e))
        if item:
            item.emitiu = True
        else:
            itens[id(e)] = MinhaEmissao(e, emitiu=True)
    return sorted(itens.values(), key=lambda i: (i.emissao.data_emissao, i.emissao.id or 0), reverse=True)


def tabelas(linhas: list[LinhaComissao], com_custos: bool = True) -> tuple[list, list, list, list]:
    """(títulos do resumo, linhas do resumo, títulos das emissões, linhas das emissões) do mês.

    Na lista das emissões, a que foi vendida por mais de uma pessoa aparece uma vez para cada vendedor, com os
    valores já na parte dele (a soma de cada vendedor bate com o resumo); a venda inteira fica na última coluna."""
    cab_resumo = ["Vendedor", "Emissões", "Passageiros", "Pontos", "Vendido (R$)"]
    if com_custos:
        cab_resumo += ["Custo (R$)", "Lucro (R$)", "Regra", "% ou R$ por passagem", "Comissão (R$)"]
    resumo = []
    for l in linhas:
        linha = [l.vendedor_nome, l.quantidade, l.passageiros, l.pontos, l.vendido]
        if com_custos:
            linha += [l.custo, l.lucro, l.regra or "sem regra", l.pct or 0, l.comissao or 0]
        resumo.append(linha)
    cab = ["Data", "Vendedor", "Localizador", "Trecho", "Cliente", "Programa", "Conta", "Passageiros", "Pontos",
           "Venda (R$)", "Taxas (R$)"]
    if com_custos:
        cab += ["Custo (R$)", "Lucro (R$)"]
    # "Venda para": agência (só existe quem emitiu, e é dele a venda) ou cliente final (quem emitiu e quem vendeu)
    cab += ["Venda para", "Agência", "Agente", "Emitida por", "Parte do vendedor (%)", "Dividiu com", "Venda inteira (R$)"]
    emissoes = []
    for l in linhas:
        for p in l.partes:
            e = p.emissao
            conta = f"{e.conta.colaborador.nome}" if e.conta else (e.forma or "")
            linha = [e.data_emissao.strftime("%d/%m/%Y"), l.vendedor_nome, e.localizador or "", e.rota, e.cliente_nome or "",
                     e.programa or "", conta, p.passageiros, p.pontos, p.venda or 0, p.taxas]
            if com_custos:
                linha += [p.custo or 0, p.lucro if p.lucro is not None else ""]
            linha += [e.tipo_venda, e.agencia.nome if e.agencia_id and e.agencia else "",
                      (e.agente or "") if e.agencia_id else "",      # quem pediu na agência
                      e.emissor_nome or "", p.percentual, ", ".join(p.com), e.preco_venda or 0]
            emissoes.append(linha)
    return cab_resumo, resumo, cab, emissoes


def em_csv(linhas: list[LinhaComissao], com_custos: bool = True) -> bytes:
    """As mesmas duas tabelas da planilha em CSV, num .zip: comissoes.csv (por vendedor) e emissoes.csv."""
    from ..exportar import csv_em_bytes, texto_csv, zip_de_csvs

    cab_resumo, resumo, cab, emissoes = tabelas(linhas, com_custos)

    def celulas(lista):
        return [[texto_csv(v, "dinheiro" if isinstance(v, float) else "") for v in linha] for linha in lista]

    return zip_de_csvs({"comissoes.csv": csv_em_bytes(cab_resumo, celulas(resumo)),
                        "emissoes.csv": csv_em_bytes(cab, celulas(emissoes))})


def planilha(linhas: list[LinhaComissao], ano: int, mes: int, com_custos: bool = True) -> bytes:
    """Planilha .xlsx com o resumo por vendedor e a lista das emissões do mês."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    cab_resumo, linhas_resumo, cab, linhas_emissoes = tabelas(linhas, com_custos)
    wb = Workbook()
    resumo = wb.active
    resumo.title = "Comissões"
    resumo.append([f"Comissões de {nome_do_mes(ano, mes)}"])
    resumo["A1"].font = Font(bold=True, size=13)
    resumo.append(cab_resumo)
    for linha in linhas_resumo:
        resumo.append(linha)

    detalhe = wb.create_sheet("Emissões")
    detalhe.append(cab)
    for linha in linhas_emissoes:
        detalhe.append(linha)

    for ws, linha_cab in ((resumo, 2), (detalhe, 1)):
        for c in ws[linha_cab]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1B468F")
        for coluna in ws.columns:
            largura = max(len(str(c.value or "")) for c in coluna[linha_cab - 1:]) + 2
            ws.column_dimensions[coluna[0].column_letter].width = max(10, min(40, largura))
    saida = io.BytesIO()
    wb.save(saida)
    return saida.getvalue()
