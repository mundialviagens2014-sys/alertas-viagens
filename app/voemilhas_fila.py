"""O voo mais barato de cada busca no Voe Milhas vira promoção na Fila de envio, marcada para conferir.

Decisão do dono (14/12/2026), sobre "todas promoções e voos que o sistema encontrar se tiver com preço bom seja mandado
para os clientes cadastrados no envio":
- preço bom, no Voe Milhas, é "o mais barato da busca";
- vai "só para quem pediu o trecho" (o cruzamento de sempre: origem, destino, datas e o valor máximo do cliente);
- as promoções vindas do Voe Milhas "param para conferir": entram com o aviso de revisão, e só depois de alguém
  marcar "Conferida" seguem o caminho das outras (fila, página do cliente e WhatsApp automático, se estiver ligado).

A busca continua manual (gasta créditos): nada aqui chama o Voe Milhas.
"""
from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from . import voemilhas as vm
from .models import Promocao
from .models_mvo import BuscaVoeMilhas
from .parser import PromocaoExtraida
from .servicos import (
    _interesses_ativos,
    formatar_milhas,
    formatar_preco,
    interesse_compativel,
    registrar_promocao,
)

FONTE = "voemilhas"
AVISO = "Voo achado no Voe Milhas (o mais barato da busca): confira o preço e as datas antes de enviar."


@dataclass
class Achado:
    """O mais barato de uma busca: o voo da ida e, se a busca foi de ida e volta, o da volta (do mesmo programa)."""
    ida: vm.Voo
    volta: vm.Voo | None
    data_ida: date
    data_volta: date | None

    @property
    def milhas(self) -> int:
        return self.ida.milhas + (self.volta.milhas if self.volta else 0)

    @property
    def taxa(self) -> float:
        return round(self.ida.taxa + (self.volta.taxa if self.volta else 0), 2)

    @property
    def preco(self) -> float | None:
        """O preço de venda de uma pessoa pela Lista de preços (milhas + taxas); None sem preço na lista."""
        partes = [v.venda for v in (self.ida, self.volta) if v is not None]
        return None if any(x is None for x in partes) else round(sum(partes), 2)


@dataclass
class NaFila:
    situacao: str                    # criada, ja_estava, sem_voo, sem_par, sem_cliente
    achado: Achado | None = None
    promocao: Promocao | None = None
    clientes: int = 0

    @property
    def recado(self) -> tuple[str, str] | None:
        """(texto, tipo do aviso) para mostrar a quem buscou; None quando não há o que dizer."""
        a = self.achado
        if self.situacao == "sem_par":
            return ("A ida e a volta não têm voo do mesmo programa: nada foi para a Fila de envio.", "erro")
        if a is None:
            return None
        trecho = f"{a.ida.origem} → {a.ida.destino}"
        if self.situacao == "sem_cliente":
            return (f"Nenhum cliente cadastrado quer {trecho} nessas datas: o mais barato não foi para a Fila de envio.", "ok")
        valor = f"{a.ida.programa}, {formatar_milhas(a.milhas)}" + (f", {formatar_preco(a.preco)} por pessoa" if a.preco else "")
        if self.situacao == "ja_estava":
            return (f"O mais barato ({valor}) já tinha ido para a Fila de envio (mesmo preço e mesma data).", "ok")
        if self.situacao != "criada":
            return None
        quem = "1 cliente quer" if self.clientes == 1 else f"{self.clientes} clientes querem"
        return (f"O mais barato ({valor}) entrou na Fila de envio para conferir: {quem} esse trecho. Ele só segue "
                "para os clientes depois de alguém marcar “Conferida”.", "ok")


def _lista(buscas) -> list[BuscaVoeMilhas]:
    """Uma busca, várias (uma por companhia) ou nenhuma: sempre uma lista."""
    if buscas is None:
        return []
    return [b for b in (buscas if isinstance(buscas, (list, tuple)) else [buscas]) if b is not None]


def _data(busca) -> date | None:
    busca = (_lista(busca) or [None])[0]
    try:
        return date.fromisoformat(str(vm.parametros_de(busca).get("departureDate") or ""))
    except ValueError:
        return None


def _ordem(preco: float | None, milhas: int) -> tuple:
    """Quem tem preço na Lista de preços vem antes (compara em reais); o resto compara pelas milhas."""
    return (preco is None, preco if preco is not None else milhas, milhas)


def mais_barato(db: Session, ida: BuscaVoeMilhas | None, volta: BuscaVoeMilhas | None = None) -> Achado | None | str:
    """O mais barato da busca, pelo preço de uma pessoa (cliente final). Só ida: o voo mais barato. Ida e volta: o par
    mais barato dentro do mesmo programa (a promoção tem um programa só). Devolve None se não há voo e "sem_par" se
    a ida e a volta não têm programa em comum."""
    data_ida = _data(ida)
    voos_ida = vm.voos_das_buscas(db, _lista(ida), "B2C", passageiros=1)
    if not voos_ida or data_ida is None:
        return None
    if not _lista(volta):
        return Achado(voos_ida[0], None, data_ida, None)
    data_volta = _data(volta)
    voos_volta = vm.voos_das_buscas(db, _lista(volta), "B2C", passageiros=1)
    if not voos_volta or data_volta is None:
        return None
    # as listas já vêm do mais barato para o mais caro: o primeiro de cada programa é o melhor dele
    melhor_ida: dict[str, vm.Voo] = {}
    for v in voos_ida:
        melhor_ida.setdefault(v.programa, v)
    melhor_volta: dict[str, vm.Voo] = {}
    for v in voos_volta:
        melhor_volta.setdefault(v.programa, v)
    pares = [Achado(melhor_ida[p], melhor_volta[p], data_ida, data_volta) for p in melhor_ida if p in melhor_volta]
    if not pares:
        return "sem_par"
    return min(pares, key=lambda a: _ordem(a.preco, a.milhas))


def dados_da_promocao(a: Achado) -> PromocaoExtraida:
    """A promoção como o resto do MVO entende: passagem em milhas, com o preço de venda em reais quando a Lista de
    preços cobre o programa (é o valor que vai na mensagem; sem ele, a mensagem vai com as milhas)."""
    companhias = {v.companhia for v in (a.ida, a.volta) if v is not None and v.companhia}
    return PromocaoExtraida(
        origem=a.ida.origem, destino=a.ida.destino, preco=a.preco, milhas=a.milhas, programa=a.ida.programa or None,
        data_inicio=a.data_ida, data_fim=a.data_volta or a.data_ida,   # só ida: um dia só (casa com quem quer essa data)
        companhia=companhias.pop() if len(companhias) == 1 else None,
        tipo_viagem="ida_volta" if a.volta else "ida", confianca=1.0)


def _linha_do_voo(nome: str, v: vm.Voo, dia: date) -> str:
    partes = [f"{nome}: {v.origem} → {v.destino}", dia.strftime("%d/%m/%Y"), v.numero,
              f"{v.saida} → {v.chegada}" if v.saida and v.chegada else "", v.paradas_detalhe,
              f"{v.duracao} no total" if v.duracao else "",
              f"{formatar_milhas(v.milhas)} + {formatar_preco(v.taxa)} de taxa"]
    return " · ".join(p for p in partes if p)


def texto_para_conferir(a: Achado, quem: str = "") -> str:
    """O que a equipe lê em "Texto original" na fila: de onde veio o preço e como ele foi montado."""
    linhas = [f"Voe Milhas · o mais barato da busca{' de ' + quem if quem else ''}", _linha_do_voo("Ida", a.ida, a.data_ida)]
    if a.volta and a.data_volta:
        linhas.append(_linha_do_voo("Volta", a.volta, a.data_volta))
    linhas.append(f"Programa: {a.ida.programa} · {formatar_milhas(a.milhas)} + {formatar_preco(a.taxa)} de taxas, por pessoa")
    if a.preco is not None:
        linhas.append(f"Preço de venda pela Lista de preços (cliente final): {formatar_preco(a.preco)} por pessoa, com as taxas")
    else:
        linhas.append("Sem preço na Lista de preços para esse programa: a mensagem vai com as milhas, sem as taxas.")
    return "\n".join(linhas)


def clientes_que_querem(db: Session, dados: PromocaoExtraida) -> int:
    """Quantos clientes ativos têm um trecho que combina com essa promoção (sem gravar nada)."""
    promo = Promocao(fonte=FONTE, tipo="passagem", origem=dados.origem, destino=dados.destino, preco=dados.preco,
                     milhas=dados.milhas, programa=dados.programa, data_inicio=dados.data_inicio, data_fim=dados.data_fim,
                     tipo_viagem=dados.tipo_viagem)
    return len({i.cliente_id for i in _interesses_ativos(db) if interesse_compativel(i, promo)})


def por_na_fila(db: Session, ida: BuscaVoeMilhas | None, volta: BuscaVoeMilhas | None = None, quem: str = "") -> NaFila:
    """Depois de uma busca de voos: põe o mais barato na Fila de envio, para conferir, se algum cliente quer o trecho."""
    ida, volta = _lista(ida), _lista(volta)
    if not ida or vm.parametros_de(ida[0]).get("cabin") not in (None, "economy"):
        return NaFila("sem_voo")       # executiva é cotação sob medida, não alerta de preço bom
    achado = mais_barato(db, ida, volta)
    if achado is None:
        return NaFila("sem_voo")
    if achado == "sem_par":
        return NaFila("sem_par")
    dados = dados_da_promocao(achado)
    interessados = clientes_que_querem(db, dados)
    if not interessados:
        return NaFila("sem_cliente", achado)
    ids = [("ida", ",".join(str(b.id) for b in ida))] + ([("volta", ",".join(str(b.id) for b in volta))] if volta else [])
    # para conferir: o aviso segura a promoção fora do envio automático e da página do cliente até o "Conferida"
    r = registrar_promocao(db, texto=texto_para_conferir(achado, quem), dados=dados, fonte=FONTE,
                           fonte_detalhe=("busca de " + quem)[:160] if quem else None,
                           link_fonte="/voos?" + "&".join(f"{k}={v}" for k, v in ids), aviso=AVISO)
    if r.promocao is None:
        return NaFila("sem_voo", achado)
    if r.motivo == "duplicada":
        return NaFila("ja_estava", achado, r.promocao, interessados)
    return NaFila("criada", achado, r.promocao, r.matches)
