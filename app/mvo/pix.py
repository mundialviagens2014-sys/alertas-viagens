"""PIX "copia e cola" (BR Code) e o QR Code dele, montados no próprio MVO, sem serviço de pagamento e sem custo.

É o QR estático do PIX (padrão EMV do Banco Central): leva a chave de quem recebe, o nome, a cidade, o valor e
um identificador da cobrança. Quem paga lê o QR ou cola o código no aplicativo do banco, e o dinheiro cai direto na
conta da chave. O MVO não fica sabendo do pagamento: quem confirma é a equipe, quando o dinheiro cai.
"""
import io
import re
import unicodedata

TIPOS_CHAVE = {"cnpj": "CNPJ", "cpf": "CPF", "telefone": "Telefone", "email": "E-mail", "aleatoria": "Chave aleatória"}
GUI = "br.gov.bcb.pix"


class ChaveInvalida(ValueError):
    """A chave PIX não tem o formato do tipo escolhido."""


def _so_digitos(texto: str) -> str:
    return re.sub(r"\D", "", texto or "")


def normalizar_chave(tipo: str, chave: str) -> str:
    """A chave como o PIX espera: CPF/CNPJ só com dígitos, telefone com +55, e-mail e chave aleatória em minúsculas."""
    chave = (chave or "").strip()
    if tipo == "cpf":
        digitos = _so_digitos(chave)
        if len(digitos) != 11:
            raise ChaveInvalida("O CPF da chave PIX precisa ter 11 dígitos.")
        return digitos
    if tipo == "cnpj":
        digitos = _so_digitos(chave)
        if len(digitos) != 14:
            raise ChaveInvalida("O CNPJ da chave PIX precisa ter 14 dígitos.")
        return digitos
    if tipo == "telefone":
        digitos = _so_digitos(chave)
        if digitos.startswith("55") and len(digitos) in (12, 13):
            digitos = digitos[2:]
        if len(digitos) not in (10, 11):
            raise ChaveInvalida("O telefone da chave PIX precisa ter DDD e número (ex.: 85 99999-8888).")
        return "+55" + digitos
    if tipo == "email":
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", chave) or len(chave) > 77:
            raise ChaveInvalida("O e-mail da chave PIX não parece um e-mail.")
        return chave.lower()
    if tipo == "aleatoria":
        limpa = chave.lower()
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", limpa):
            raise ChaveInvalida("A chave aleatória tem 36 caracteres, como 123e4567-e89b-12d3-a456-426614174000.")
        return limpa
    raise ChaveInvalida("Escolha o tipo da chave PIX.")


def sem_acento(texto: str, limite: int) -> str:
    """Nome e cidade do recebedor: sem acentos e sem símbolos, no tamanho que o padrão aceita."""
    plano = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    plano = re.sub(r"[^A-Za-z0-9 .\-]", " ", plano)
    return " ".join(plano.split())[:limite].strip()


def crc16(texto: str) -> str:
    """CRC16-CCITT (polinômio 0x1021, início 0xFFFF), em 4 dígitos hexadecimais: o campo 63 do código."""
    crc = 0xFFFF
    for byte in texto.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return f"{crc:04X}"


def _campo(numero: str, valor: str) -> str:
    return f"{numero}{len(valor):02d}{valor}"


def identificador(texto: str) -> str:
    """O identificador (txid) do QR estático: só letras e números, até 25. Vazio vira "***" (sem identificador)."""
    limpo = re.sub(r"[^A-Za-z0-9]", "", texto or "")[:25]
    return limpo or "***"


def copia_e_cola(chave: str, nome: str, cidade: str, valor: float | None = None, txid: str = "") -> str:
    """O código PIX copia-e-cola. `chave` já normalizada (normalizar_chave). Sem valor, quem paga digita."""
    nome, cidade = sem_acento(nome, 25) or "RECEBEDOR", sem_acento(cidade, 15) or "BRASIL"
    conta = _campo("00", GUI) + _campo("01", chave)
    corpo = _campo("00", "01") + _campo("26", conta) + _campo("52", "0000") + _campo("53", "986")
    if valor and valor > 0:
        corpo += _campo("54", f"{valor:.2f}")
    corpo += (_campo("58", "BR") + _campo("59", nome) + _campo("60", cidade)
              + _campo("62", _campo("05", identificador(txid))) + "6304")
    return corpo + crc16(corpo)


def qr_png(codigo: str, escala: int = 8) -> bytes:
    """O QR Code do código copia-e-cola, em PNG (preto no branco, com a margem que os leitores pedem)."""
    import segno

    saida = io.BytesIO()
    segno.make(codigo, error="m").save(saida, kind="png", scale=escala, border=3)
    return saida.getvalue()
