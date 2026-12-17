"""Computador virtual: a tela no MVO, a entrada com passe assinado, a configuração (script para a Oracle) e o aviso
que a máquina manda durante a instalação."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Usuario
from ..models_mvo import ContaPrograma, PerfilComputador
from ..mvo import bilhetes, computador
from ..mvo.contas import registrar
from ..web import IntOpcional, Inteiro, avisar, exigir, exigir_uma, ip_de, render, voltar

rotas = APIRouter()
pode_usar = exigir("milhas_ver", "senhas")
pode_configurar = exigir("configurar")
pode_ver_estado = exigir_uma("senhas", "configurar")
SEM_CACHE = {"Cache-Control": "no-store"}


def _perfil_padrao(db: Session, usuario: Usuario, perfil: int | None, conta) -> PerfilComputador | None:
    """A conta do computador virtual que a tela abre: a pedida; a ligada à conta do programa que veio no link; ou a
    última que esta pessoa abriu."""
    if perfil:
        return db.get(PerfilComputador, perfil)
    if conta:
        return db.query(PerfilComputador).filter(PerfilComputador.conta_id == conta.id).first()
    return (db.query(PerfilComputador).filter(PerfilComputador.usado_por == usuario.nome)
            .order_by(PerfilComputador.usado_em.desc()).first())


@rotas.get("/computador")
def tela(request: Request, conta: IntOpcional = None, perfil: IntOpcional = None, db: Session = Depends(get_db),
         usuario: Usuario = Depends(pode_usar)):
    endereco = computador.endereco(db)
    conta_escolhida = db.get(ContaPrograma, conta) if conta else None
    pem = computador.certificado(db)
    escolhido = _perfil_padrao(db, usuario, perfil, conta_escolhida)
    nome_sugerido = (f"{conta_escolhida.programa} · {conta_escolhida.colaborador.nome}"[:80]
                     if conta_escolhida else "")
    return render(request, "mvo/computador.html", usuario, pronto=computador.pronto(db), endereco=endereco,
                  perfis=computador.perfis(db), perfil=escolhido, nome_sugerido=nome_sugerido,
                  modo=computador.modo(db), tem_certificado=bool(pem), digital=computador.impressao_digital(pem),
                  conta=conta_escolhida, relato=computador.ler_relato(db), fora=computador.endereco_fora(db),
                  dentro=computador.na_agencia(db, ip_de(request)))


@rotas.get("/computador/certificado.crt")
def baixar_certificado(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_usar)):
    """O certificado da rede da agência (só a parte pública): cada PC instala uma vez para abrir o Mac sem aviso."""
    pem = computador.certificado(db)
    if not pem:
        avisar(request, "O Mac ainda não mandou o certificado. Confira em Configurações → Computador virtual.", "erro")
        return voltar("/computador")
    return Response(pem.strip() + "\n", media_type="application/x-x509-ca-cert", headers={
        **SEM_CACHE, "Content-Disposition": 'attachment; filename="certificado-computador-virtual-mvo.crt"'})


@rotas.post("/computador/perfis")
def criar_perfil(request: Request, nome: str = Form(""), conta: IntOpcional = Form(None),
                 db: Session = Depends(get_db), usuario: Usuario = Depends(pode_usar)):
    """Qualquer colaborador cria uma conta no computador virtual (um navegador novo, com os logins guardados)."""
    conta_programa = db.get(ContaPrograma, conta) if conta else None
    try:
        perfil = computador.criar_perfil(db, nome, usuario.nome, conta_programa.id if conta_programa else None)
    except ValueError as erro:
        avisar(request, str(erro), "erro")
        return voltar("/computador")
    registrar(db, usuario, "computador_conta", "computador", f"criou a conta {perfil.nome}", ip_de(request))
    db.commit()
    return voltar(f"/computador?perfil={perfil.id}")


@rotas.post("/computador/perfis/{perfil_id}/renomear")
def renomear_perfil(request: Request, perfil_id: int, nome: str = Form(""), db: Session = Depends(get_db),
                    usuario: Usuario = Depends(pode_usar)):
    perfil = db.get(PerfilComputador, perfil_id)
    if not perfil:
        return voltar("/computador")
    antigo = perfil.nome
    try:
        computador.renomear_perfil(db, perfil, nome)
    except ValueError as erro:
        avisar(request, str(erro), "erro")
        return voltar(f"/computador?perfil={perfil.id}")
    registrar(db, usuario, "computador_conta", "computador", f"renomeou a conta {antigo} → {perfil.nome}",
              ip_de(request))
    db.commit()
    return voltar(f"/computador?perfil={perfil.id}")


@rotas.get("/computador/abrir")
def abrir(request: Request, quadro: Inteiro = 0, onde: str = "", perfil: IntOpcional = None,
          db: Session = Depends(get_db), usuario: Usuario = Depends(pode_usar)):
    """onde: 'lan' (rede da agência), 'fora' (pela internet, se o acesso de fora estiver ligado) ou nada: a página
    escolhe depois de conferir o que este computador alcança; sem escolha, só vai pela internet quem claramente não
    está na agência."""
    if not computador.pronto(db):
        avisar(request, "O computador virtual ainda não foi configurado.", "erro")
        return voltar("/computador")
    ip = ip_de(request)
    if onde in ("fora", "lan"):
        fora = onde == "fora"
    else:
        fora = computador.na_agencia(db, ip) == "nao"
    fora = fora and bool(computador.endereco_fora(db))
    escolhido = _perfil_padrao(db, usuario, perfil, None)  # sem conta no link: a última que a pessoa abriu
    if not escolhido:
        avisar(request, "Escolha qual conta abrir (ou crie uma).", "erro")
        return voltar("/computador")
    computador.marcar_uso(escolhido, usuario.nome)
    destino = computador.url_entrada(db, usuario, fora=fora, perfil=escolhido)
    detalhe = (f"conta {escolhido.nome} · " + ("dentro do MVO" if quadro else "em aba nova")
               + (" · de fora da agência" if fora else ""))
    registrar(db, usuario, "computador_aberto", "computador", detalhe, ip)
    db.commit()
    return RedirectResponse(destino, status_code=303, headers=SEM_CACHE)


@rotas.get("/computador/estado")
def estado(db: Session = Depends(get_db), usuario: Usuario = Depends(pode_ver_estado)):
    return JSONResponse(computador.estado(db), headers=SEM_CACHE)


# ---------------------------------------------------------------- configuração


@rotas.get("/configuracoes/computador")
def configurar(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    tem_segredo = bool(computador.segredo(db))
    endereco = computador.endereco(db)
    script = computador.script_instalacao(db, str(request.base_url)) if tem_segredo else None
    pem = computador.certificado(db)
    return render(request, "mvo/computador_config.html", usuario, tem_segredo=tem_segredo, endereco=endereco,
                  script=script, relato=computador.ler_relato(db), modo=computador.modo(db),
                  fora=computador.endereco_fora(db),
                  problema=computador.problema_na_instalacao(db),
                  digital=computador.impressao_digital(pem),
                  dentro=computador.mesmo_site(endereco, str(request.base_url)) if endereco else None,
                  base=computador.dominio_base(request.url.hostname),
                  reinicio=computador.situacao_reinicio(db))


@rotas.post("/configuracoes/computador")
def salvar(request: Request, acao: str = Form(...), endereco: str = Form(""), robo: str = Form(""),
           fora: str = Form(""), db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    if acao == "gerar_mac":
        if not computador.segredo(db):
            computador.gerar_segredo(db)
        token = bilhetes.gerar_token(db) if robo == "1" else None  # o token do robô aparece só nesta tela
        com_fora = fora == "1"
        comando = computador.comando_mac(db, str(request.base_url), token, com_fora)
        extras = [texto for texto, ligado in (("o robô de bilhetes", token), ("o acesso de fora da agência", com_fora))
                  if ligado]
        registrar(db, usuario, "computador_configurado", "computador",
                  "gerou o comando do Mac" + (f" (com {' e '.join(extras)})" if extras else ""), ip_de(request))
        db.commit()
        resposta = render(request, "mvo/computador_mac.html", usuario, comando=comando, com_robo=bool(token),
                          com_fora=com_fora)
        resposta.headers["Cache-Control"] = "no-store"
        return resposta
    if acao == "reiniciar":
        if not computador.pronto(db):
            avisar(request, "O computador virtual ainda não foi configurado.", "erro")
            return voltar("/configuracoes/computador")
        computador.pedir_reinicio(db, usuario.nome)
        registrar(db, usuario, "computador_configurado", "computador", "pediu para reiniciar", ip_de(request))
        db.commit()
        if computador.situacao_reinicio(db)["ligado"]:
            avisar(request, "Pedido enviado. Em até 1 minuto o computador virtual reinicia: depois, abra a tela de novo.")
        else:
            avisar(request, "Pedido guardado, mas o Mac ainda não tem o reiniciador. Veja o aviso abaixo.", "erro")
        return voltar("/configuracoes/computador")
    if acao == "gerar":
        if computador.segredo(db):
            avisar(request, "O script já foi gerado. Para começar do zero, use “Apagar configuração”.", "erro")
            return voltar("/configuracoes/computador")
        computador.gerar_segredo(db)
        detalhe, texto = "gerou o script", "Script gerado. Siga os passos abaixo na Oracle."
    elif acao == "endereco":
        try:
            novo = computador.salvar_endereco(db, endereco)
        except ValueError as erro:
            avisar(request, str(erro), "erro")
            return voltar("/configuracoes/computador#endereco")
        detalhe, texto = f"endereço: {novo or '(apagado)'}", "Endereço salvo."
    elif acao == "apagar":
        computador.apagar(db)
        detalhe, texto = "apagou a configuração", "Configuração apagada. A máquina antiga para de aceitar entradas."
    else:
        return voltar("/configuracoes/computador")
    registrar(db, usuario, "computador_configurado", "computador", detalhe, ip_de(request))
    db.commit()
    avisar(request, texto)
    return voltar("/configuracoes/computador")


@rotas.get("/configuracoes/computador/inicializacao.sh")
def baixar_script(request: Request, db: Session = Depends(get_db), usuario: Usuario = Depends(pode_configurar)):
    try:
        script = computador.script_instalacao(db, str(request.base_url))
    except ValueError as erro:
        avisar(request, str(erro), "erro")
        return voltar("/configuracoes/computador")
    registrar(db, usuario, "computador_configurado", "computador", "baixou o script de inicialização", ip_de(request))
    db.commit()
    return PlainTextResponse(script, media_type="text/x-shellscript", headers={
        **SEM_CACHE, "Content-Disposition": 'attachment; filename="computador-virtual-mvo.sh"'})


# ---------------------------------------------------------------- aviso da máquina (sem login: vale a assinatura)


@rotas.post("/api/computador/pedido")
async def pedido(request: Request, db: Session = Depends(get_db)):
    """O reiniciador do Mac pergunta se alguém pediu para reiniciar (sem login: vale a assinatura)."""
    tamanho = request.headers.get("content-length", "")
    if not tamanho.isdigit() or int(tamanho) > 2000:
        return JSONResponse({"erro": "pedido recusado"}, status_code=413)
    corpo = await request.body()
    try:
        resposta = computador.atender_reiniciador(db, corpo, request.headers.get("x-assinatura"))
    except ValueError:
        return JSONResponse({"erro": "pedido recusado"}, status_code=403)
    db.commit()
    return JSONResponse(resposta, headers=SEM_CACHE)


@rotas.post("/api/computador/relato")
async def relato(request: Request, db: Session = Depends(get_db)):
    tamanho = request.headers.get("content-length", "")
    if not tamanho.isdigit() or int(tamanho) > 8000:  # o aviso tem menos de 1 KB: nem lê corpo grande
        return JSONResponse({"erro": "relato recusado"}, status_code=413)
    corpo = await request.body()
    try:
        computador.registrar_relato(db, corpo, request.headers.get("x-assinatura"), ip_de(request))
    except ValueError:
        return JSONResponse({"erro": "relato recusado"}, status_code=403)
    db.commit()
    return {"ok": True}
