"""Aeroportos conhecidos, apelidos de cidades e agrupamento por região metropolitana.

Cada código (aeroporto ou código de cidade) aponta para (nome exibido, grupo).
Dois códigos do mesmo grupo são considerados o mesmo lugar no matching
(ex.: GRU, CGH e VCP atendem São Paulo).
Para incluir um aeroporto, adicione uma linha em AEROPORTOS e, se quiser,
apelidos em APELIDOS.
"""
import unicodedata

AEROPORTOS: dict[str, tuple[str, str]] = {
    # --- Brasil ---
    "SAO": ("São Paulo (todos)", "SAO"),
    "GRU": ("São Paulo – Guarulhos", "SAO"),
    "CGH": ("São Paulo – Congonhas", "SAO"),
    "VCP": ("Campinas – Viracopos", "SAO"),
    "RIO": ("Rio de Janeiro (todos)", "RIO"),
    "GIG": ("Rio de Janeiro – Galeão", "RIO"),
    "SDU": ("Rio de Janeiro – Santos Dumont", "RIO"),
    "BHZ": ("Belo Horizonte (todos)", "BHZ"),
    "CNF": ("Belo Horizonte – Confins", "BHZ"),
    "PLU": ("Belo Horizonte – Pampulha", "BHZ"),
    "BSB": ("Brasília", "BSB"),
    "SSA": ("Salvador", "SSA"),
    "FOR": ("Fortaleza", "FOR"),
    "REC": ("Recife", "REC"),
    "NAT": ("Natal", "NAT"),
    "MCZ": ("Maceió", "MCZ"),
    "JPA": ("João Pessoa", "JPA"),
    "AJU": ("Aracaju", "AJU"),
    "SLZ": ("São Luís", "SLZ"),
    "THE": ("Teresina", "THE"),
    "JDO": ("Juazeiro do Norte", "JDO"),
    "JJD": ("Jericoacoara", "JJD"),
    "PNZ": ("Petrolina", "PNZ"),
    "IOS": ("Ilhéus", "IOS"),
    "BPS": ("Porto Seguro", "BPS"),
    "FEN": ("Fernando de Noronha", "FEN"),
    "IMP": ("Imperatriz", "IMP"),
    "BEL": ("Belém", "BEL"),
    "MAO": ("Manaus", "MAO"),
    "STM": ("Santarém", "STM"),
    "MCP": ("Macapá", "MCP"),
    "BVB": ("Boa Vista", "BVB"),
    "PVH": ("Porto Velho", "PVH"),
    "RBR": ("Rio Branco", "RBR"),
    "PMW": ("Palmas", "PMW"),
    "POA": ("Porto Alegre", "POA"),
    "CWB": ("Curitiba", "CWB"),
    "FLN": ("Florianópolis", "FLN"),
    "NVT": ("Navegantes", "NVT"),
    "IGU": ("Foz do Iguaçu", "IGU"),
    "LDB": ("Londrina", "LDB"),
    "MGF": ("Maringá", "MGF"),
    "GYN": ("Goiânia", "GYN"),
    "CGB": ("Cuiabá", "CGB"),
    "CGR": ("Campo Grande", "CGR"),
    "VIX": ("Vitória", "VIX"),
    "UDI": ("Uberlândia", "UDI"),
    "RAO": ("Ribeirão Preto", "RAO"),
    "SJP": ("São José do Rio Preto", "SJP"),
    # --- América do Sul, Central e Caribe ---
    "BUE": ("Buenos Aires (todos)", "BUE"),
    "EZE": ("Buenos Aires – Ezeiza", "BUE"),
    "AEP": ("Buenos Aires – Aeroparque", "BUE"),
    "BRC": ("Bariloche", "BRC"),
    "MDZ": ("Mendoza", "MDZ"),
    "SCL": ("Santiago", "SCL"),
    "MVD": ("Montevidéu", "MVD"),
    "PDP": ("Punta del Este", "PDP"),
    "ASU": ("Assunção", "ASU"),
    "LIM": ("Lima", "LIM"),
    "CUZ": ("Cusco", "CUZ"),
    "BOG": ("Bogotá", "BOG"),
    "MDE": ("Medellín", "MDE"),
    "CTG": ("Cartagena", "CTG"),
    "ADZ": ("San Andrés", "ADZ"),
    "UIO": ("Quito", "UIO"),
    "PTY": ("Cidade do Panamá", "PTY"),
    "MEX": ("Cidade do México", "MEX"),
    "CUN": ("Cancún", "CUN"),
    "PUJ": ("Punta Cana", "PUJ"),
    "HAV": ("Havana", "HAV"),
    "AUA": ("Aruba", "AUA"),
    "CUR": ("Curaçao", "CUR"),
    # --- América do Norte ---
    "NYC": ("Nova York (todos)", "NYC"),
    "JFK": ("Nova York – JFK", "NYC"),
    "EWR": ("Nova York – Newark", "NYC"),
    "LGA": ("Nova York – LaGuardia", "NYC"),
    "MIA": ("Miami", "MIA"),
    "FLL": ("Fort Lauderdale", "FLL"),
    "MCO": ("Orlando", "MCO"),
    "ATL": ("Atlanta", "ATL"),
    "BOS": ("Boston", "BOS"),
    "ORD": ("Chicago", "ORD"),
    "WAS": ("Washington (todos)", "WAS"),
    "IAD": ("Washington – Dulles", "WAS"),
    "IAH": ("Houston", "IAH"),
    "DFW": ("Dallas", "DFW"),
    "LAS": ("Las Vegas", "LAS"),
    "LAX": ("Los Angeles", "LAX"),
    "SFO": ("San Francisco", "SFO"),
    "YYZ": ("Toronto", "YYZ"),
    "YUL": ("Montreal", "YUL"),
    # --- Europa ---
    "LIS": ("Lisboa", "LIS"),
    "OPO": ("Porto", "OPO"),
    "FAO": ("Faro", "FAO"),
    "MAD": ("Madri", "MAD"),
    "BCN": ("Barcelona", "BCN"),
    "PAR": ("Paris (todos)", "PAR"),
    "CDG": ("Paris – Charles de Gaulle", "PAR"),
    "ORY": ("Paris – Orly", "PAR"),
    "LON": ("Londres (todos)", "LON"),
    "LHR": ("Londres – Heathrow", "LON"),
    "LGW": ("Londres – Gatwick", "LON"),
    "ROM": ("Roma (todos)", "ROM"),
    "FCO": ("Roma – Fiumicino", "ROM"),
    "MIL": ("Milão (todos)", "MIL"),
    "MXP": ("Milão – Malpensa", "MIL"),
    "VCE": ("Veneza", "VCE"),
    "AMS": ("Amsterdã", "AMS"),
    "BRU": ("Bruxelas", "BRU"),
    "FRA": ("Frankfurt", "FRA"),
    "MUC": ("Munique", "MUC"),
    "BER": ("Berlim", "BER"),
    "ZRH": ("Zurique", "ZRH"),
    "GVA": ("Genebra", "GVA"),
    "VIE": ("Viena", "VIE"),
    "PRG": ("Praga", "PRG"),
    "DUB": ("Dublin", "DUB"),
    "ATH": ("Atenas", "ATH"),
    "IST": ("Istambul", "IST"),
    # --- Oriente Médio, África, Ásia, Oceania ---
    "DXB": ("Dubai", "DXB"),
    "DOH": ("Doha", "DOH"),
    "TLV": ("Tel Aviv", "TLV"),
    "CAI": ("Cairo", "CAI"),
    "JNB": ("Joanesburgo", "JNB"),
    "CPT": ("Cidade do Cabo", "CPT"),
    "LAD": ("Luanda", "LAD"),
    "TYO": ("Tóquio (todos)", "TYO"),
    "NRT": ("Tóquio – Narita", "TYO"),
    "HND": ("Tóquio – Haneda", "TYO"),
    "ICN": ("Seul", "ICN"),
    "PEK": ("Pequim", "PEK"),
    "BKK": ("Bangkok", "BKK"),
    "SIN": ("Singapura", "SIN"),
    "MLE": ("Maldivas", "MLE"),
    "SYD": ("Sydney", "SYD"),
}

# Apelidos (sem acento, minúsculos) -> código
APELIDOS: dict[str, str] = {
    "sao paulo": "SAO", "sampa": "SAO", "sp": "SAO", "guarulhos": "GRU", "congonhas": "CGH",
    "campinas": "VCP", "viracopos": "VCP",
    "rio de janeiro": "RIO", "rio": "RIO", "galeao": "GIG", "santos dumont": "SDU",
    "belo horizonte": "BHZ", "bh": "BHZ", "confins": "CNF",
    "brasilia": "BSB", "salvador": "SSA", "fortaleza": "FOR", "recife": "REC", "natal": "NAT",
    "maceio": "MCZ", "joao pessoa": "JPA", "aracaju": "AJU", "sao luis": "SLZ", "teresina": "THE",
    "juazeiro do norte": "JDO", "jericoacoara": "JJD", "jeri": "JJD", "petrolina": "PNZ",
    "ilheus": "IOS", "porto seguro": "BPS", "fernando de noronha": "FEN", "noronha": "FEN",
    "imperatriz": "IMP", "belem": "BEL", "manaus": "MAO", "santarem": "STM", "macapa": "MCP",
    "boa vista": "BVB", "porto velho": "PVH", "rio branco": "RBR", "palmas": "PMW",
    "porto alegre": "POA", "curitiba": "CWB", "florianopolis": "FLN", "floripa": "FLN",
    "navegantes": "NVT", "foz do iguacu": "IGU", "londrina": "LDB", "maringa": "MGF",
    "goiania": "GYN", "cuiaba": "CGB", "campo grande": "CGR", "vitoria": "VIX",
    "uberlandia": "UDI", "ribeirao preto": "RAO", "sao jose do rio preto": "SJP",
    "buenos aires": "BUE", "bariloche": "BRC", "mendoza": "MDZ", "santiago": "SCL",
    "santiago do chile": "SCL", "montevideu": "MVD", "punta del este": "PDP", "assuncao": "ASU",
    "lima": "LIM", "cusco": "CUZ", "bogota": "BOG", "medellin": "MDE", "cartagena": "CTG",
    "san andres": "ADZ", "quito": "UIO", "panama": "PTY", "cidade do panama": "PTY",
    "cidade do mexico": "MEX", "cancun": "CUN", "punta cana": "PUJ", "havana": "HAV",
    "aruba": "AUA", "curacao": "CUR",
    "nova york": "NYC", "nova iorque": "NYC", "new york": "NYC", "ny": "NYC", "miami": "MIA",
    "fort lauderdale": "FLL", "orlando": "MCO", "atlanta": "ATL", "boston": "BOS",
    "chicago": "ORD", "washington": "WAS", "houston": "IAH", "dallas": "DFW",
    "las vegas": "LAS", "los angeles": "LAX", "san francisco": "SFO", "toronto": "YYZ",
    "montreal": "YUL",
    "lisboa": "LIS", "porto": "OPO", "faro": "FAO", "madri": "MAD", "madrid": "MAD",
    "barcelona": "BCN", "paris": "PAR", "londres": "LON", "london": "LON", "roma": "ROM",
    "milao": "MIL", "veneza": "VCE", "amsterda": "AMS", "amsterdam": "AMS", "bruxelas": "BRU",
    "frankfurt": "FRA", "munique": "MUC", "berlim": "BER", "zurique": "ZRH", "genebra": "GVA",
    "viena": "VIE", "praga": "PRG", "dublin": "DUB", "atenas": "ATH", "istambul": "IST",
    "dubai": "DXB", "doha": "DOH", "tel aviv": "TLV", "cairo": "CAI", "joanesburgo": "JNB",
    "cidade do cabo": "CPT", "luanda": "LAD", "toquio": "TYO", "tokyo": "TYO", "seul": "ICN",
    "pequim": "PEK", "bangkok": "BKK", "singapura": "SIN", "maldivas": "MLE", "sydney": "SYD",
}

# Lugares que não são uma cidade com aeroporto: países, estados e regiões (sem acento, minúsculos). O alerta de
# promoção casa pelo aeroporto, por isso o cadastro pede a cidade e sugere as que conhece:
# chave -> (nome para mostrar, "país" | "estado" | "região", cidades sugeridas).
LUGARES_AMPLOS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    # --- países com cidades na tabela ---
    "brasil": ("Brasil", "país", ("RIO", "SSA", "SAO")),
    "portugal": ("Portugal", "país", ("LIS", "OPO", "FAO")),
    "espanha": ("Espanha", "país", ("MAD", "BCN")),
    "franca": ("França", "país", ("PAR",)),
    "italia": ("Itália", "país", ("ROM", "MIL", "VCE")),
    "inglaterra": ("Inglaterra", "país", ("LON",)),
    "reino unido": ("Reino Unido", "país", ("LON",)),
    "alemanha": ("Alemanha", "país", ("FRA", "MUC", "BER")),
    "holanda": ("Holanda", "país", ("AMS",)),
    "paises baixos": ("Países Baixos", "país", ("AMS",)),
    "belgica": ("Bélgica", "país", ("BRU",)),
    "suica": ("Suíça", "país", ("ZRH", "GVA")),
    "austria": ("Áustria", "país", ("VIE",)),
    "republica tcheca": ("República Tcheca", "país", ("PRG",)),
    "tchequia": ("Tchéquia", "país", ("PRG",)),
    "irlanda": ("Irlanda", "país", ("DUB",)),
    "grecia": ("Grécia", "país", ("ATH",)),
    "turquia": ("Turquia", "país", ("IST",)),
    "estados unidos": ("Estados Unidos", "país", ("MIA", "MCO", "NYC")),
    "estados unidos da america": ("Estados Unidos", "país", ("MIA", "MCO", "NYC")),
    "eua": ("EUA", "país", ("MIA", "MCO", "NYC")),
    "usa": ("EUA", "país", ("MIA", "MCO", "NYC")),
    "uk": ("Reino Unido", "país", ("LON",)),
    "emirados": ("Emirados Árabes", "país", ("DXB",)),
    "canada": ("Canadá", "país", ("YYZ", "YUL")),
    "mexico": ("México", "país", ("CUN", "MEX")),
    "argentina": ("Argentina", "país", ("BUE", "BRC", "MDZ")),
    "chile": ("Chile", "país", ("SCL",)),
    "uruguai": ("Uruguai", "país", ("MVD", "PDP")),
    "paraguai": ("Paraguai", "país", ("ASU",)),
    "peru": ("Peru", "país", ("LIM", "CUZ")),
    "colombia": ("Colômbia", "país", ("BOG", "CTG", "MDE")),
    "equador": ("Equador", "país", ("UIO",)),
    "republica dominicana": ("República Dominicana", "país", ("PUJ",)),
    "cuba": ("Cuba", "país", ("HAV",)),
    "emirados arabes": ("Emirados Árabes", "país", ("DXB",)),
    "emirados arabes unidos": ("Emirados Árabes Unidos", "país", ("DXB",)),
    "catar": ("Catar", "país", ("DOH",)),
    "qatar": ("Catar", "país", ("DOH",)),
    "israel": ("Israel", "país", ("TLV",)),
    "egito": ("Egito", "país", ("CAI",)),
    "africa do sul": ("África do Sul", "país", ("JNB", "CPT")),
    "angola": ("Angola", "país", ("LAD",)),
    "japao": ("Japão", "país", ("TYO",)),
    "coreia do sul": ("Coreia do Sul", "país", ("ICN",)),
    "coreia": ("Coreia", "país", ("ICN",)),
    "china": ("China", "país", ("PEK",)),
    "tailandia": ("Tailândia", "país", ("BKK",)),
    "australia": ("Austrália", "país", ("SYD",)),
    # --- países sem cidade na tabela (o cadastro só pede a cidade) ---
    **{chave: (nome, "país", ()) for chave, nome in {
        "india": "Índia", "russia": "Rússia", "marrocos": "Marrocos", "indonesia": "Indonésia", "vietna": "Vietnã",
        "nova zelandia": "Nova Zelândia", "noruega": "Noruega", "suecia": "Suécia", "dinamarca": "Dinamarca",
        "finlandia": "Finlândia", "polonia": "Polônia", "hungria": "Hungria", "croacia": "Croácia",
        "escocia": "Escócia", "islandia": "Islândia", "bolivia": "Bolívia", "venezuela": "Venezuela",
        "costa rica": "Costa Rica", "jamaica": "Jamaica", "bahamas": "Bahamas", "filipinas": "Filipinas",
        "malasia": "Malásia", "nepal": "Nepal", "quenia": "Quênia", "tanzania": "Tanzânia",
        "mocambique": "Moçambique", "cabo verde": "Cabo Verde", "arabia saudita": "Arábia Saudita",
        "jordania": "Jordânia", "romenia": "Romênia", "bulgaria": "Bulgária", "malta": "Malta",
    }.items()},
    # --- estados do Brasil (São Paulo e Rio de Janeiro são também cidades: valem como cidade) ---
    "ceara": ("Ceará", "estado", ("FOR", "JJD", "JDO")),
    "bahia": ("Bahia", "estado", ("SSA", "BPS", "IOS")),
    "pernambuco": ("Pernambuco", "estado", ("REC", "FEN", "PNZ")),
    "rio grande do norte": ("Rio Grande do Norte", "estado", ("NAT",)),
    "paraiba": ("Paraíba", "estado", ("JPA",)),
    "alagoas": ("Alagoas", "estado", ("MCZ",)),
    "sergipe": ("Sergipe", "estado", ("AJU",)),
    "maranhao": ("Maranhão", "estado", ("SLZ", "IMP")),
    "piaui": ("Piauí", "estado", ("THE",)),
    "minas gerais": ("Minas Gerais", "estado", ("BHZ", "UDI")),
    "minas": ("Minas Gerais", "estado", ("BHZ", "UDI")),
    "espirito santo": ("Espírito Santo", "estado", ("VIX",)),
    "parana": ("Paraná", "estado", ("CWB", "IGU", "LDB")),
    "santa catarina": ("Santa Catarina", "estado", ("FLN", "NVT")),
    "rio grande do sul": ("Rio Grande do Sul", "estado", ("POA",)),
    "goias": ("Goiás", "estado", ("GYN",)),
    "mato grosso": ("Mato Grosso", "estado", ("CGB",)),
    "mato grosso do sul": ("Mato Grosso do Sul", "estado", ("CGR",)),
    "distrito federal": ("Distrito Federal", "estado", ("BSB",)),
    "tocantins": ("Tocantins", "estado", ("PMW",)),
    "amazonas": ("Amazonas", "estado", ("MAO",)),
    "para": ("Pará", "estado", ("BEL", "STM")),
    "amapa": ("Amapá", "estado", ("MCP",)),
    "roraima": ("Roraima", "estado", ("BVB",)),
    "rondonia": ("Rondônia", "estado", ("PVH",)),
    "acre": ("Acre", "estado", ("RBR",)),
    # --- regiões ---
    "europa": ("Europa", "região", ("LIS", "PAR", "ROM")),
    "asia": ("Ásia", "região", ("TYO", "BKK", "DXB")),
    "africa": ("África", "região", ("JNB", "CPT", "CAI")),
    "caribe": ("Caribe", "região", ("PUJ", "CUN", "AUA")),
    "oriente medio": ("Oriente Médio", "região", ("DXB", "DOH", "TLV")),
    "america do sul": ("América do Sul", "região", ("BUE", "SCL", "LIM")),
    "america do norte": ("América do Norte", "região", ("MIA", "NYC", "YYZ")),
    "america central": ("América Central", "região", ("PTY", "CUN")),
    "oceania": ("Oceania", "região", ("SYD",)),
    "nordeste": ("Nordeste", "região", ("REC", "SSA", "NAT")),
    "sudeste": ("Sudeste", "região", ("RIO", "SAO", "BHZ")),
    "sul do brasil": ("Sul do Brasil", "região", ("POA", "FLN", "CWB")),
    "regiao sul": ("Região Sul", "região", ("POA", "FLN", "CWB")),
    "centro-oeste": ("Centro-Oeste", "região", ("BSB", "GYN", "CGB")),
    "centro oeste": ("Centro-Oeste", "região", ("BSB", "GYN", "CGB")),
    "regiao norte": ("Região Norte", "região", ("MAO", "BEL")),
    "exterior": ("Exterior", "região", ()),
    "internacional": ("Internacional", "região", ()),
    "nacional": ("Nacional", "região", ()),
}

# Os códigos do Brasil: a primeira parte da tabela, até a América do Sul ("BUE"). A busca de fotos dos destinos
# acrescenta "Brasil" ao nome (Natal, Salvador e Bonito, sozinhos, trazem outra coisa).
BRASIL = frozenset(list(AEROPORTOS)[:list(AEROPORTOS).index("BUE")])

# Regiões dos destinos, na ordem da tabela acima: cada uma começa no código indicado. O Instagram escolhe as
# promoções por elas (só nacionais, só internacionais, só Europa...).
REGIOES: dict[str, str] = {
    "brasil": "Brasil (nacional)",
    "america_sul": "América do Sul, Central e Caribe",
    "america_norte": "Estados Unidos e Canadá",
    "europa": "Europa",
    "mundo": "Oriente Médio, África, Ásia e Oceania",
}
REGIOES_CURTAS = {"brasil": "o Brasil", "america_sul": "a América do Sul e o Caribe",
                  "america_norte": "os Estados Unidos e o Canadá", "europa": "a Europa",
                  "mundo": "a Ásia, a África e o Oriente Médio"}
_COMECO_DAS_REGIOES = {"SAO": "brasil", "BUE": "america_sul", "NYC": "america_norte", "LIS": "europa", "DXB": "mundo"}


def _regioes_da_tabela() -> dict[str, str]:
    atual, regioes = "brasil", {}
    for codigo in AEROPORTOS:
        atual = _COMECO_DAS_REGIOES.get(codigo, atual)
        regioes[codigo] = atual
    return regioes


REGIAO_DO_CODIGO = _regioes_da_tabela()

# Códigos de cidade que também são palavras comuns em maiúsculas; não são lidos
# como sigla solta no texto (ex.: "R$ 2 MIL"). Continuam válidos no cadastro.
SIGLAS_AMBIGUAS = {"MIL", "PAR", "ROM", "WAS", "SIN"}


def sem_acento(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in texto if not unicodedata.combining(c)).lower()


def grupo(codigo: str | None) -> str | None:
    if not codigo:
        return None
    info = AEROPORTOS.get(codigo.upper())
    return info[1] if info else codigo.upper()


def codigos_do_lugar(codigo: str | None) -> list[str]:
    """Todos os códigos da mesma cidade: 'SAO' -> ['CGH', 'GRU', 'SAO', 'VCP']; 'LIS' -> ['LIS']."""
    if not codigo:
        return []
    g = grupo(codigo)
    return sorted({c for c, (_, gr) in AEROPORTOS.items() if gr == g} | {codigo.upper(), g})


def mesmo_lugar(a: str | None, b: str | None) -> bool:
    """True se os dois códigos atendem a mesma cidade (ou se um é o código da cidade do outro)."""
    return bool(a and b) and grupo(a) == grupo(b)


def nome(codigo: str | None) -> str:
    if not codigo:
        return "Qualquer destino"
    info = AEROPORTOS.get(codigo.upper())
    return info[0] if info else codigo.upper()


def nome_curto(codigo: str | None) -> str:
    """Nome da cidade sem o detalhe do aeroporto (para mensagens ao cliente)."""
    if not codigo:
        return "qualquer destino"
    return nome(codigo).split(" – ")[0].replace(" (todos)", "")


def resolver(entrada: str | None) -> str | None:
    """Converte o que a equipe digitou (código ou nome da cidade) em código. None se desconhecido."""
    if not entrada or not entrada.strip():
        return None
    bruto = entrada.strip()
    if bruto.upper() in AEROPORTOS:
        return bruto.upper()
    chave = sem_acento(bruto)
    if chave in APELIDOS:
        return APELIDOS[chave]
    for codigo, (exibicao, _) in AEROPORTOS.items():
        if sem_acento(exibicao) == chave:
            return codigo
    return None


def regiao(codigo: str | None) -> str | None:
    """'FOR' → 'brasil', 'LIS' → 'europa'. None para código vazio ou fora da tabela."""
    return REGIAO_DO_CODIGO.get((codigo or "").upper())


def codigos_das_regioes(regioes) -> list[str]:
    return sorted(c for c, r in REGIAO_DO_CODIGO.items() if r in regioes)


def opcoes() -> list[tuple[str, str]]:
    """Lista (código, nome) para os campos de seleção do site, ordenada por nome."""
    return sorted(((c, f"{n} ({c})") for c, (n, _) in AEROPORTOS.items()), key=lambda x: sem_acento(x[1]))


# ---------------------------------------------------------------- conferência do que o cliente digita


def _chave_lugar(texto: str | None) -> str:
    return " ".join(sem_acento(texto or "").replace(".", " ").split())


def lugar_amplo(texto: str | None) -> tuple[str, str, list[str]] | None:
    """País, estado ou região no lugar da cidade: (nome, "país" | "estado" | "região", cidades sugeridas).
    None quando o texto é uma cidade conhecida (São Paulo e Rio de Janeiro valem como cidade) ou desconhecido."""
    if resolver(texto):
        return None
    achado = LUGARES_AMPLOS.get(_chave_lugar(texto))
    if not achado:
        return None
    nome_lugar, tipo, codigos = achado
    return nome_lugar, tipo, [nome_curto(c) for c in codigos]


def _lista_ou(nomes: list[str]) -> str:
    return nomes[0] if len(nomes) == 1 else f"{', '.join(nomes[:-1])} ou {nomes[-1]}"


def pedir_cidade(texto: str | None) -> str | None:
    """A mensagem para quem escreveu um país, estado ou região no lugar da cidade (None se não for o caso)."""
    amplo = lugar_amplo(texto)
    if not amplo:
        return None
    nome_lugar, tipo, cidades = amplo
    artigo = "uma" if tipo == "região" else "um"
    exemplo = f", por exemplo: {_lista_ou(cidades)}" if cidades else ""
    return f"“{nome_lugar}” é {artigo} {tipo}. Escreva a cidade{exemplo}."


def cidades_conhecidas() -> dict[str, str]:
    """{chave sem acento: nome da cidade} de tudo o que `resolver` aceita pelo nome (sem os códigos)."""
    cidades = {}
    for codigo, (exibicao, _) in AEROPORTOS.items():
        cidades[_chave_lugar(exibicao)] = nome_curto(codigo)
        cidades.setdefault(_chave_lugar(nome_curto(codigo)), nome_curto(codigo))
    for apelido, codigo in APELIDOS.items():
        cidades.setdefault(_chave_lugar(apelido), nome_curto(codigo))
    return cidades


def parecidas(texto: str | None, quantas: int = 2) -> list[str]:
    """Cidades conhecidas com o nome parecido com o digitado (erro de digitação): "Lisbao" → ["Lisboa"]."""
    import difflib

    cidades = cidades_conhecidas()
    achadas = []
    for chave in difflib.get_close_matches(_chave_lugar(texto), list(cidades), n=quantas * 2, cutoff=0.8):
        if cidades[chave] not in achadas:
            achadas.append(cidades[chave])
    return achadas[:quantas]
