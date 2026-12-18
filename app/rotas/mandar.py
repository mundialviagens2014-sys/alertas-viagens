"""Mandar para clientes: escolher para quem vai uma promoção (ver app/mandar.py), e transformar um voo achado no
Voe Milhas numa promoção pronta para mandar."""
import re
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import mandar
from .. import voemilhas as vm
from .. import voemilhas_fila as vmf
from ..database import get_db
from ..models import Cliente, Match, Promocao, Usuario
from ..servicos import registrar_promocao
from ..web import Inteiro, avisar, exigir, render, voltar

rotas = APIRouter()
pode_alertas = exigir("alertas")
pode_buscar = exigir("milhas_ver", "emitir")


def _ids(valores: list[str]) -> list[int]:
    """Os clientes escolhidos: o id puro (caixinhas) ou "Nome (#12)" (campo de busca)."""
    saida = []
    for v in valores:
        m = re.search(r"#?(\d+)\)?\s*$", str(v).strip())
        if m:
            saida.append(int(m.group(1)))
    return saida


@rotas.get("/promocoes/{promo_id}/mandar", response_class=HTMLResponse)
def tela(promo_id: int, request: Request, cliente: Inteiro = 0, db: Session = Depends(get_db),
         usuario: Usuario = Depends(pode_alertas)):
    p = db.get(Promocao, promo_id)
    if p is None:
        raise HTTPException(404)
    na_fila = db.scalars(select(Match).where(Match.promocao_id == p.id).order_by(Match.id)).all()
    clientes = db.execute(select(Cliente.id, Cliente.nome, Cliente.telefone).where(Cliente.ativo.is_(True))
                          .order_by(Cliente.nome)).all()
    marcado = db.get(Cliente, cliente) if cliente else None   # veio da pesquisa de um cliente: ele já vem escolhido
    return render(request, "mandar.html", usuario, p=p, na_fila=na_fila, sugestoes=mandar.sugestoes(db, p),
                  clientes=clientes, marcado=marcado, pagina="promocoes")


@rotas.post("/promocoes/{promo_id}/mandar")
async def escolher(promo_id: int, request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    p = db.get(Promocao, promo_id)
    if p is None:
        raise HTTPException(404)
    form = await request.form()
    ids = _ids([*form.getlist("cliente"), *form.getlist("cliente_busca")])
    if not ids:
        avisar(request, "Escolha pelo menos um cliente.", "erro")
        return voltar(f"/promocoes/{p.id}/mandar")
    novos = mandar.adicionar(db, p, ids)
    db.commit()
    if novos:
        avisar(request, f"{novos} cliente{'s' if novos != 1 else ''} na Fila de envio com esta promoção: "
                        "é só mandar pelo WhatsApp.")
    else:
        avisar(request, "Esses clientes já estavam na fila com esta promoção.")
    return voltar(mandar.destino_na_fila(p))


def _achar(voos: list, chave: str):
    """O voo da lista pelo "programa|número|horário" que a tela mandou (a ordem da lista pode mudar com o preço)."""
    return next((v for v in voos if f"{v.programa}|{v.numero}|{v.saida}" == chave), None)


@rotas.post("/voos/promocao")
async def voo_para_promocao(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_buscar)):
    """Um voo (ou o par de ida e volta) da busca do Voe Milhas vira promoção, com o preço de uma pessoa pela Lista de
    preços, e abre "Mandar para clientes". A pessoa escolheu o voo: não precisa da conferência das automáticas.
    Só a volta (sem ida): vira uma promoção só de ida no sentido da volta."""
    form = await request.form()
    # cada sentido pode ter várias buscas (uma por companhia): "12,13,14"
    buscas_ida = vm.buscas_da_lista(db, form.get("ida"))
    buscas_volta = vm.buscas_da_lista(db, form.get("volta"))
    if not buscas_ida and buscas_volta:   # o botão de um voo da lista da volta
        buscas_ida, buscas_volta = buscas_volta, []
    voo = _achar(vm.voos_das_buscas(db, buscas_ida, "B2C", passageiros=1), str(form.get("voo") or ""))
    volta = _achar(vm.voos_das_buscas(db, buscas_volta, "B2C", passageiros=1), str(form.get("voo_volta") or "")) \
        if buscas_volta else None
    if voo is None or (buscas_volta and volta is None):
        avisar(request, "Esse voo não está mais na busca. Busque de novo.", "erro")
        return voltar("/voos")
    ids_ida = ",".join(str(b.id) for b in buscas_ida)
    ids_volta = ",".join(str(b.id) for b in buscas_volta)
    if volta is not None and volta.programa != voo.programa:
        avisar(request, "A ida e a volta precisam ser do mesmo programa para virar uma promoção só.", "erro")
        return voltar(f"/voos?ida={ids_ida}&volta={ids_volta}")
    achado = vmf.Achado(voo, volta, vmf._data(buscas_ida) or date.today(), vmf._data(buscas_volta) if volta else None)
    r = registrar_promocao(db, texto=vmf.texto_para_conferir(achado, usuario.nome), dados=vmf.dados_da_promocao(achado),
                           fonte=vmf.FONTE, fonte_detalhe=f"escolhido por {usuario.nome}"[:160],
                           link_fonte=f"/voos?ida={ids_ida}" + (f"&volta={ids_volta}" if volta else ""))
    if r.promocao is not None and r.promocao.precisa_revisao and r.promocao.fonte == vmf.FONTE:
        # o mesmo voo já tinha entrado sozinho na fila "para conferir": quem o escolheu na tabela viu o preço e as datas
        r.promocao.confianca, r.promocao.alerta = 1.0, None
    db.commit()
    if r.promocao is None:
        avisar(request, "Não consegui montar a promoção com esse voo.", "erro")
        return voltar("/voos")
    return voltar(f"/promocoes/{r.promocao.id}/mandar")


def _numero(valor) -> float | None:
    try:
        n = float(str(valor or "").replace(",", "."))
    except ValueError:
        return None
    return round(n, 2) if n > 0 else None


@rotas.post("/hoteis/promocao")
async def hotel_para_promocao(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_alertas)):
    """Um hotel da pesquisa vira promoção de hotel (preço total das noites, ou o da noite) e abre "Mandar para
    clientes". Vai para quem quer aquela cidade, como as outras promoções de hotel."""
    from .. import aeroportos
    from ..parser import PromocaoExtraida

    form = await request.form()
    nome, cidade = str(form.get("nome") or "").strip()[:160], str(form.get("cidade") or "").strip()[:120]
    try:
        entrada, saida = date.fromisoformat(str(form.get("entrada"))), date.fromisoformat(str(form.get("saida")))
    except ValueError:
        entrada = saida = None
    total, noite = _numero(form.get("preco_total")), _numero(form.get("preco_noite"))
    if not nome or not (total or noite):
        avisar(request, "Esse hotel não tem preço para as datas: não dá para mandar como promoção.", "erro")
        return voltar("/hoteis")
    noites = (saida - entrada).days if entrada and saida else None
    detalhe = f"{noites} noite{'s' if noites != 1 else ''}" if noites else ""
    estrelas = int(_numero(form.get("estrelas")) or 0)
    dados = PromocaoExtraida(destino=aeroportos.resolver(cidade), preco=total or noite, data_inicio=entrada, data_fim=saida,
                             tipo="hotel", titulo=nome, lugar=cidade, confianca=1.0,
                             resumo=" · ".join(x for x in (f"{'★' * estrelas}" if estrelas else "", detalhe,
                                                           str(form.get("quarto") or "").strip()[:120],
                                                           f"{form.get('adultos') or 2} adultos",
                                                           "preço total" if total else "preço por noite") if x),
                             link=str(form.get("site") or "")[:500] or None)
    texto = f"Hotel {nome} em {cidade}" + (f", {entrada:%d/%m} a {saida:%d/%m/%Y}" if entrada and saida else "") + \
        f": R$ {(total or noite):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + (" no total" if total else " por noite")
    r = registrar_promocao(db, texto=texto, dados=dados, fonte="manual", fonte_detalhe=f"pesquisa de hotéis · {usuario.nome}"[:160])
    db.commit()
    if r.promocao is None:
        avisar(request, "Não consegui montar a promoção com esse hotel.", "erro")
        return voltar("/hoteis")
    cliente = str(form.get("cliente") or "")
    return voltar(f"/promocoes/{r.promocao.id}/mandar" + (f"?cliente={cliente}" if cliente.isdigit() else ""))
