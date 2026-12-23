"""Importar horarios de primeiro uso.

O prestador que comecou a usar o HoraCerta no meio do mes traz o que tinha anotado (papel,
bloco de notas, WhatsApp, planilha) dos dias ANTERIORES ao primeiro registro feito no sistema.
Tudo cai numa previa para conferir; so depois de confirmar vira horario. Depois de confirmada a
importacao nao se edita: pode ser desfeita inteira em ate 24 horas, se nenhum relatorio gerado
incluir esses dias.

Regras de periodo (sempre recalculadas no servidor, nunca confiando no navegador):
- so dias ate ontem e antes do primeiro horario proprio (nao importado) do cliente;
- no maximo 62 dias para tras;
- nao antes do inicio do atendimento quando ele foi escolhido pela pessoa (diferente do dia em
  que o cliente foi cadastrado). Quando o inicio ficou no padrao (dia do cadastro), a importacao
  pode trazer dias anteriores e, ao confirmar, o inicio do atendimento passa para o 1o dia importado;
- dia que ja tem horario, dia de relatorio ja gerado, hoje e dias futuros ficam recusados.
"""

import base64
import csv
import hashlib
import io
import json
import logging
import re
import unicodedata
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .services import compute_day_total, format_hhmm

logger = logging.getLogger(__name__)

MAX_DAYS_BACK = 62
MAX_ROWS = 400
MAX_TIMES_PER_DAY = 12
MAX_TEXT_CHARS = 20000
MAX_NOTE_CHARS = 200
MAX_SHEET_BYTES = 2 * 1024 * 1024
MAX_SHEET_UNZIPPED_BYTES = 40 * 1024 * 1024
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_PHOTO_PIXELS = 50_000_000
PHOTO_MAX_SIDE = 1568
# Corpo inteiro do envio (foto + campos do formulario): checado antes de o Django ler o arquivo.
MAX_REQUEST_BYTES = MAX_PHOTO_BYTES + 1024 * 1024

SHEET_EXTENSIONS = (".xlsx", ".csv")
PHOTO_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")

STATUS_OK = "ok"
STATUS_INCOMPLETE = "incompleto"
STATUS_REFUSED = "recusado"

WEEKDAYS_PT = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]


class ImportInputError(Exception):
    """Problema no que a pessoa enviou (mensagem pronta para mostrar na tela)."""


class ImportConflict(Exception):
    """A importacao mudou de situacao (ja confirmada, desfeita, prazo vencido...)."""


# ---------------------------------------------------------------------------------------------
# Leitura de datas e horarios
# ---------------------------------------------------------------------------------------------

_ISO_DATE = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
# dd/mm, dd/mm/aa, dd/mm/aaaa (separador / . -). Nao pega pedaco de horario (10:30/11:30).
_BR_DATE = re.compile(r"(?<![\d:hH])(\d{1,2})[/.\-](\d{1,2})(?:[/.\-](\d{4}|\d{2}))?(?!\d|[:hH]\d)")
_TOKEN = re.compile(r"[^\s\-–—;,/|]+")
# 8, 8h, 8h30, 08:00, 08:00h e 08:00:00 (segundos, comum em .csv salvo pelo Excel: ignorados).
_TIME_TOKEN = re.compile(r"(\d{1,2})(?:[:h.](\d{2})(?::\d{2})?)?(h|hs|hr|hrs|min)?")
_TIME_4DIGITS = re.compile(r"(\d{2})(\d{2})h?")
_CONNECTORS = {
    "a", "as", "às", "ate", "até", "e", "das", "da", "de", "do", "dás", "x", "h", "hs", "hr", "hrs",
    "hora", "horas", "entrada", "entradas", "saida", "saída", "saidas", "saídas", "entrei", "sai", "saí",
    "volta", "voltei", "retorno", "intervalo", "almoço", "almoco", "pausa", "inicio", "início", "fim",
}
_FORMULA_PREFIX = "=+-@\t\r"
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_note(value):
    """Observacao segura: sem caracteres de controle, sem cara de formula de planilha, curta."""
    text = _CONTROL_CHARS.sub(" ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    text = text.lstrip(_FORMULA_PREFIX + " ").strip()
    return text[:MAX_NOTE_CHARS]


def _normalize(text):
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return text.strip().lower()


def _infer_year(day, month, today):
    """Data sem ano: a ocorrencia mais recente que nao passa de hoje."""
    for year in (today.year, today.year - 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate <= today:
            return candidate
    raise ValueError("data inválida")


def _build_date(day, month, year_raw, today):
    if year_raw:
        year = int(year_raw)
        if year < 100:
            year += 2000
        if not 2000 <= year <= 2100:
            raise ValueError("ano inválido")
        return date(year, month, day)
    return _infer_year(day, month, today)


def find_date(text, today):
    """(data, inicio, fim, problema) da primeira data encontrada no texto."""
    iso = _ISO_DATE.search(text)
    if iso:
        try:
            value = date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
            return value, iso.start(), iso.end(), ""
        except ValueError:
            return None, iso.start(), iso.end(), f"Data inválida: {iso.group(0)}"
    first_invalid = None
    for match in _BR_DATE.finditer(text):
        try:
            value = _build_date(int(match.group(1)), int(match.group(2)), match.group(3), today)
            return value, match.start(), match.end(), ""
        except ValueError:
            if first_invalid is None:
                first_invalid = match
    if first_invalid is not None:
        return None, first_invalid.start(), first_invalid.end(), f"Data inválida: {first_invalid.group(0)}"
    return None, 0, 0, ""


def _classify_token(raw):
    """('time', (h, m), forte?) | ('conn',) | ('invalid', texto) | ('word',)"""
    token = raw.lower().strip(".:")
    if not token:
        return ("conn",)
    if token in _CONNECTORS:
        return ("conn",)
    match = _TIME_TOKEN.fullmatch(token)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        strong = bool(match.group(2) or match.group(3))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return ("time", (hour, minute), strong)
        return ("invalid", raw) if strong else ("word",)
    match = _TIME_4DIGITS.fullmatch(token)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return ("time", (hour, minute), True)
        return ("invalid", raw)
    return ("word",)


def parse_times_and_note(text):
    """Le os horarios de um trecho de linha; o que vem depois do ultimo horario e observacao.

    Horario "forte" tem ':' ou 'h' (08:00, 8h, 8h30) ou 4 digitos (0800). Numero solto (8, 12)
    so conta como horario antes do ultimo horario forte, ou numa linha so de numeros soltos.
    """
    items = []
    for match in _TOKEN.finditer(text):
        items.append((match, _classify_token(match.group(0))))

    problems = [f"Horário inválido: {item[1][1]}" for item in items if item[1][0] == "invalid"]
    strong_positions = [i for i, (_m, kind) in enumerate(items) if kind[0] == "time" and kind[2]]
    times = []
    last_time_index = -1
    if strong_positions:
        last_strong = strong_positions[-1]
        for index, (_match, kind) in enumerate(items[: last_strong + 1]):
            if kind[0] == "time":
                times.append(kind[1])
        last_time_index = last_strong
    else:
        for index, (_match, kind) in enumerate(items):
            if kind[0] == "time":
                times.append(kind[1])
                last_time_index = index
            elif kind[0] == "conn":
                continue
            else:
                break

    note = ""
    if last_time_index >= 0:
        rest_start = items[last_time_index][0].end()
        rest_items = items[last_time_index + 1:]
    else:
        rest_start = 0
        rest_items = items
    if any(kind[0] in ("word", "time") for _m, kind in rest_items):
        note = clean_note(text[rest_start:].strip(" -–—;,/|"))
    return times, note, problems


def parse_times_field(text):
    """Campo de horarios da previa ("08:00 12:00 13:00 17:00"): tudo precisa ser horario."""
    times = []
    problems = []
    for match in _TOKEN.finditer(text or ""):
        kind = _classify_token(match.group(0))
        if kind[0] == "time":
            times.append(kind[1])
        elif kind[0] == "conn":
            continue
        else:
            problems.append(f"Horário inválido: {match.group(0)}")
    return times, problems


def _fmt_time(hm):
    return f"{hm[0]:02d}:{hm[1]:02d}"


def _unique_sorted_times(times):
    """Ordena e tira repeticoes (mesmo HH:MM no mesmo dia), como no registro manual."""
    unique = sorted(set(times))
    return [_fmt_time(hm) for hm in unique], len(times) - len(unique)


def _make_row(line, source, day, times, note, problems):
    formatted, repeated = _unique_sorted_times(times)
    row = {
        "line": line,
        "source": clean_note(source)[:160] if source else "",
        "date": day.isoformat() if day else "",
        "times": formatted,
        "note": clean_note(note),
        "problems": list(problems),
        "warnings": [],
    }
    if repeated:
        row["warnings"].append("Horário repetido no mesmo dia foi considerado uma vez só.")
    return row


def _merge_same_day(rows):
    """Duas linhas do mesmo dia (ex.: manha e tarde em mensagens separadas) viram uma."""
    merged = []
    by_date = {}
    for row in rows:
        key = row["date"]
        target = by_date.get(key) if key and not row["problems"] else None
        if target is None or target["problems"]:
            merged.append(row)
            if key and not row["problems"]:
                by_date.setdefault(key, row)
            continue
        all_times = sorted(set(target["times"]) | set(row["times"]))
        repeated = len(target["times"]) + len(row["times"]) - len(all_times)
        target["times"] = all_times
        target["note"] = clean_note("; ".join(n for n in (target["note"], row["note"]) if n))
        target["source"] = clean_note(f"{target['source']} | {row['source']}")[:160]
        if repeated and not target["warnings"]:
            target["warnings"].append("Horário repetido no mesmo dia foi considerado uma vez só.")
        target["warnings"].append(f"Linhas do mesmo dia foram juntadas (linha {row['line']}).")
    return merged


def parse_text(text, today=None):
    """Texto colado (bloco de notas, WhatsApp, foto lida pela IA) -> linhas da previa."""
    today = today or timezone.localdate()
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > MAX_TEXT_CHARS:
        raise ImportInputError(f"O texto passou do limite de {MAX_TEXT_CHARS} caracteres. Envie em partes.")
    rows = []
    for number, raw_line in enumerate(text.split("\n"), 1):
        line = raw_line.strip()
        if not line or not re.search(r"\d", line):
            continue  # linha vazia, titulo ("Dezembro"), cabecalho sem numeros
        if len(rows) >= MAX_ROWS:
            raise ImportInputError(f"Envie no máximo {MAX_ROWS} linhas por vez.")
        day, _start, end, date_problem = find_date(line, today)
        problems = []
        if date_problem:
            problems.append(date_problem)
        elif day is None:
            problems.append("Data não reconhecida. Use o formato dd/mm, por exemplo 05/12.")
        rest = line[end:] if (day or date_problem) else line
        times, note, time_problems = parse_times_and_note(rest)
        problems.extend(time_problems)
        rows.append(_make_row(number, line, day, times, note, problems))
    if not rows:
        raise ImportInputError("Não encontramos nenhuma linha com data e horários no texto enviado.")
    return _merge_same_day(rows)


# ---------------------------------------------------------------------------------------------
# Planilha (.xlsx / .csv)
# ---------------------------------------------------------------------------------------------

def _uploaded_bytes(uploaded, limit, too_big_message):
    size = getattr(uploaded, "size", None)
    if size is not None and size > limit:
        raise ImportInputError(too_big_message)
    data = uploaded.read(limit + 1)
    if len(data) > limit:
        raise ImportInputError(too_big_message)
    if not data:
        raise ImportInputError("O arquivo enviado está vazio.")
    return data


def _cell_to_date(value, today):
    if value is None or value == "":
        return None, ""
    if isinstance(value, datetime):
        return value.date(), ""
    if isinstance(value, date):
        return value, ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 20000 <= value <= 80000:  # numero de serie de data do Excel
            from openpyxl.utils.datetime import from_excel

            try:
                return from_excel(value).date(), ""
            except (ValueError, OverflowError, TypeError):
                pass
        return None, f"Data inválida: {value}"
    text = str(value).strip()
    day, _s, _e, problem = find_date(text, today)
    if day:
        return day, ""
    return None, problem or f"Data não reconhecida: {text[:20]}"


def _cell_to_times(value):
    """Horarios de uma celula (time/datetime do Excel, fracao de dia, numero ou texto)."""
    if value is None or value == "":
        return [], []
    if isinstance(value, datetime):
        value = value.time()
    if isinstance(value, time):
        total = value.hour * 60 + value.minute + (1 if value.second >= 30 else 0)
        total = min(total, 23 * 60 + 59)
        return [(total // 60, total % 60)], []
    if isinstance(value, timedelta):
        total = int(round(value.total_seconds() / 60))
        if 0 <= total < 24 * 60:
            return [(total // 60, total % 60)], []
        return [], [f"Horário inválido: {value}"]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 0 <= value < 1:
            total = int(round(value * 24 * 60))
            total = min(total, 23 * 60 + 59)
            return [(total // 60, total % 60)], []
        if float(value).is_integer() and 0 <= value <= 23:
            return [(int(value), 0)], []
        return [], [f"Horário inválido: {value}"]
    return parse_times_field(str(value))


def _header_map(row):
    names = [_normalize(cell) if isinstance(cell, str) else "" for cell in row]
    if not any(name.startswith("data") or name == "dia" for name in names):
        return None
    date_col = next(i for i, name in enumerate(names) if name.startswith("data") or name == "dia")
    note_cols = [i for i, name in enumerate(names) if name.startswith("obs")]
    time_cols = [
        i for i, name in enumerate(names)
        if i != date_col and i not in note_cols
        and any(key in name for key in ("entrada", "saida", "horario", "hora", "inicio", "fim"))
    ]
    return {"date": date_col, "times": time_cols, "notes": note_cols}


def rows_from_table(table, today=None):
    """Linhas de planilha (listas de valores) -> linhas da previa."""
    today = today or timezone.localdate()
    table = list(table)
    mapping = None
    start = 0
    for index, row in enumerate(table[:5]):
        mapping = _header_map(row)
        if mapping:
            start = index + 1
            break
    rows = []
    for offset, row in enumerate(table[start:], start + 1):
        cells = list(row)
        if not any(cell not in (None, "") and str(cell).strip() for cell in cells):
            continue
        if mapping:
            date_value = cells[mapping["date"]] if mapping["date"] < len(cells) else None
            time_values = [cells[i] for i in mapping["times"] if i < len(cells)]
            note_values = [cells[i] for i in mapping["notes"] if i < len(cells)]
        else:
            date_value = cells[0]
            time_values, note_values = [], []
            for cell in cells[1:]:
                if isinstance(cell, str) and not parse_times_field(cell)[0]:
                    note_values.append(cell)
                else:
                    time_values.append(cell)
        note = clean_note("; ".join(str(v) for v in note_values if v not in (None, "") and str(v).strip()))
        if _normalize(note).startswith("exemplo"):
            continue  # linha de exemplo da planilha modelo
        if len(rows) >= MAX_ROWS:
            raise ImportInputError(f"Envie no máximo {MAX_ROWS} linhas por vez.")
        problems = []
        day, date_problem = _cell_to_date(date_value, today)
        if date_problem:
            problems.append(date_problem)
        elif day is None:
            problems.append("Linha sem data.")
        times = []
        for cell in time_values:
            cell_times, cell_problems = _cell_to_times(cell)
            times.extend(cell_times)
            problems.extend(cell_problems)
        source = " ".join(
            (v.strftime("%d/%m/%Y") if isinstance(v, (date, datetime)) else
             v.strftime("%H:%M") if isinstance(v, time) else str(v))
            for v in cells if v not in (None, "")
        )
        rows.append(_make_row(offset, source, day, times, note, problems))
    if not rows:
        raise ImportInputError("A planilha não tem nenhuma linha preenchida com data e horários.")
    return _merge_same_day(rows)


def _read_xlsx(data):
    if not data.startswith(b"PK\x03\x04"):
        raise ImportInputError("O arquivo não é uma planilha .xlsx válida. Salve como .xlsx ou .csv e envie de novo.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > 500 or sum(info.file_size for info in infos) > MAX_SHEET_UNZIPPED_BYTES:
                raise ImportInputError("A planilha é grande demais para importar. Envie só as colunas do modelo.")
            if "xl/workbook.xml" not in archive.namelist():
                raise ImportInputError("O arquivo não é uma planilha .xlsx válida.")
    except zipfile.BadZipFile as exc:
        raise ImportInputError("Não foi possível abrir a planilha. Salve como .xlsx ou .csv e envie de novo.") from exc

    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # arquivo corrompido ou fora do padrao
        raise ImportInputError("Não foi possível abrir a planilha. Salve como .xlsx ou .csv e envie de novo.") from exc
    try:
        sheet = workbook.worksheets[0]
        table = []
        for row in sheet.iter_rows(max_row=MAX_ROWS + 20, max_col=20, values_only=True):
            table.append(list(row))
    finally:
        workbook.close()
    return table


def _read_csv(data):
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - cp1252 aceita quase tudo
        raise ImportInputError("Não foi possível ler o arquivo .csv.")
    if "\x00" in text:
        raise ImportInputError("O arquivo .csv parece corrompido.")
    sample = next((line for line in text.splitlines() if line.strip()), "")
    delimiter = max((";", ",", "\t"), key=sample.count)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    table = []
    for row in reader:
        table.append(row[:20])
        if len(table) > MAX_ROWS + 20:
            raise ImportInputError(f"Envie no máximo {MAX_ROWS} linhas por vez.")
    return table


def parse_spreadsheet(uploaded, today=None):
    name = (getattr(uploaded, "name", "") or "").lower()
    if name.endswith(".xls"):
        raise ImportInputError("Arquivo .xls antigo não é aceito. No Excel, use Salvar como > .xlsx ou .csv.")
    if not name.endswith(SHEET_EXTENSIONS):
        raise ImportInputError("Envie a planilha em .xlsx ou .csv (use a planilha modelo).")
    data = _uploaded_bytes(uploaded, MAX_SHEET_BYTES, "A planilha passou de 2 MB. Envie só as colunas do modelo.")
    table = _read_xlsx(data) if name.endswith(".xlsx") else _read_csv(data)
    return rows_from_table(table, today=today), table


def table_as_text(table):
    """Texto resumido da planilha para guardar junto da importacao (consulta/auditoria)."""
    lines = []
    for row in table[: MAX_ROWS + 20]:
        values = []
        for value in row:
            if value in (None, ""):
                continue
            if isinstance(value, datetime):
                values.append(value.strftime("%d/%m/%Y %H:%M") if value.time() != time.min else value.strftime("%d/%m/%Y"))
            elif isinstance(value, date):
                values.append(value.strftime("%d/%m/%Y"))
            elif isinstance(value, time):
                values.append(value.strftime("%H:%M"))
            else:
                values.append(clean_note(value)[:60])
        if values:
            lines.append(" | ".join(values))
    return "\n".join(lines)[:MAX_TEXT_CHARS]


def build_template_workbook():
    """Planilha modelo para baixar e preencher."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Horários"
    headers = ["Data", "Entrada 1", "Saída 1", "Entrada 2", "Saída 2", "Entrada 3", "Saída 3", "Observação"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="E8EEF9")
        cell.alignment = Alignment(horizontal="center")
    example_day = timezone.localdate() - timedelta(days=1)
    sheet.append([example_day, time(8, 0), time(12, 0), time(13, 0), time(17, 0), None, None,
                  "Exemplo: apague esta linha antes de enviar"])
    for cell in sheet[2]:
        cell.font = Font(italic=True, color="6B7280")
    sheet["A2"].number_format = "DD/MM/YYYY"
    for column in "BCDEFG":
        sheet[f"{column}2"].number_format = "HH:MM"
    for row_index in range(3, 70):
        sheet[f"A{row_index}"].number_format = "DD/MM/YYYY"
        for column in "BCDEFG":
            sheet[f"{column}{row_index}"].number_format = "HH:MM"
    widths = {"A": 14, "B": 11, "C": 11, "D": 11, "E": 11, "F": 11, "G": 11, "H": 40}
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = "A2"

    help_sheet = workbook.create_sheet("Como preencher")
    for line in [
        "Como preencher a planilha de horários do HoraCerta",
        "",
        "1. Uma linha por dia trabalhado. Data no formato dd/mm/aaaa (ex.: 05/12/2026).",
        "2. Horários no formato 08:00. Use só as colunas de que precisar (Entrada 1 e Saída 1, depois a 2...).",
        "3. A coluna Observação é opcional.",
        "4. Apague a linha de exemplo antes de enviar.",
        "5. Salve em .xlsx (ou .csv) e envie em Importar horários. Você confere tudo antes de salvar.",
        "",
        "Só entram dias anteriores ao seu primeiro registro neste cliente, até 62 dias atrás.",
    ]:
        help_sheet.append([line])
    help_sheet["A1"].font = Font(bold=True)
    help_sheet.column_dimensions["A"].width = 100

    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


# ---------------------------------------------------------------------------------------------
# Foto do papel (leitura por IA)
# ---------------------------------------------------------------------------------------------

PHOTO_SYSTEM_PROMPT = (
    "Você lê fotos de anotações de horários de trabalho de prestadores de serviço autônomos "
    "(caderno, papel, agenda, quadro). Transcreva somente o que está escrito: para cada dia, a data "
    "e os horários na ordem em que aparecem. Não invente, não complete e não corrija horários; se "
    "um horário estiver ilegível, deixe-o de fora e explique em 'note'. Datas: use dd/mm/aaaa quando "
    "o ano estiver escrito e dd/mm quando não estiver. Horários: use HH:MM em 24 horas (8h vira 08:00; "
    "'2 da tarde' vira 14:00). Se a foto não tiver anotações de horários, devolva a lista vazia e "
    "explique em 'unreadable'."
)

PHOTO_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "days": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": "string"},
                    "times": {"type": "array", "items": {"type": "string"}},
                    "note": {"type": "string"},
                },
                "required": ["date", "times", "note"],
                "additionalProperties": False,
            },
        },
        "unreadable": {"type": "string"},
    },
    "required": ["days", "unreadable"],
    "additionalProperties": False,
}


def photo_import_enabled():
    return bool(getattr(settings, "ANTHROPIC_API_KEY", ""))


def _anthropic_client():
    """Cliente da API do Claude (separado para os testes trocarem por um duble)."""
    import anthropic

    return anthropic.Anthropic(
        api_key=settings.ANTHROPIC_API_KEY,
        timeout=getattr(settings, "HOUR_IMPORT_AI_TIMEOUT", 25.0),
        max_retries=0,
    )


def prepare_photo(uploaded):
    """Confere e reduz a foto em memoria: devolve (bytes JPEG, media_type). Nada e gravado em disco."""
    name = (getattr(uploaded, "name", "") or "").lower()
    if name and not name.endswith(PHOTO_EXTENSIONS):
        raise ImportInputError("Envie a foto em JPG, PNG ou WEBP.")
    data = _uploaded_bytes(uploaded, MAX_PHOTO_BYTES, "A foto passou de 8 MB. Tire outra foto ou reduza o tamanho.")
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = (probe.format or "").upper()
            width, height = probe.size
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        if name.endswith((".heic", ".heif")):
            raise ImportInputError(
                "Foto em HEIC (padrão do iPhone) não é aceita. Envie em JPG: no iPhone, Ajustes > Câmera > "
                "Formatos > Mais Compatível, ou tire um print da foto."
            ) from exc
        raise ImportInputError("Não foi possível abrir a imagem. Envie a foto em JPG, PNG ou WEBP.") from exc
    if fmt not in {"JPEG", "PNG", "WEBP", "MPO"}:
        raise ImportInputError("Envie a foto em JPG, PNG ou WEBP.")
    if width * height > MAX_PHOTO_PIXELS:
        raise ImportInputError("A foto tem resolução grande demais. Tire outra foto ou reduza o tamanho.")
    try:
        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image)
            image = image.convert("RGB")
            image.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=88)  # sem EXIF (localizacao, aparelho)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ImportInputError("Não foi possível abrir a imagem. Envie a foto em JPG, PNG ou WEBP.") from exc
    return output.getvalue(), "image/jpeg"


def read_photo_text(uploaded):
    """Manda a foto ao Claude e devolve texto no formato do 'Colar texto' (uma linha por dia).

    A IA so transcreve; o resultado passa pela mesma previa para a pessoa conferir.
    """
    if not photo_import_enabled():
        raise ImportInputError("A leitura por foto não está disponível no momento. Use a planilha ou cole o texto.")
    image_bytes, media_type = prepare_photo(uploaded)
    import anthropic

    try:
        response = _anthropic_client().beta.messages.create(
            model=getattr(settings, "HOUR_IMPORT_AI_MODEL", "claude-opus-5-5"),
            max_tokens=8000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={
                "effort": "low",
                "format": {"type": "json_schema", "schema": PHOTO_OUTPUT_SCHEMA},
            },
            system=PHOTO_SYSTEM_PROMPT,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": base64.standard_b64encode(image_bytes).decode("ascii"),
                        },
                    },
                    {"type": "text", "text": "Transcreva os dias e horários anotados nesta foto."},
                ],
            }],
        )
    except anthropic.APITimeoutError as exc:
        logger.warning("Importar horarios: leitura da foto passou do tempo limite.")
        raise ImportInputError("A leitura da foto demorou demais. Tente de novo ou cole o texto.") from exc
    except (anthropic.RateLimitError, anthropic.APIConnectionError) as exc:
        logger.warning("Importar horarios: servico de leitura indisponivel (%s).", type(exc).__name__)
        raise ImportInputError("A leitura da foto está indisponível agora. Tente de novo em alguns minutos.") from exc
    except anthropic.APIStatusError as exc:
        logger.error("Importar horarios: erro da API ao ler foto (status %s).", getattr(exc, "status_code", "?"))
        raise ImportInputError("Não foi possível ler a foto agora. Use a planilha ou cole o texto.") from exc

    if response.stop_reason == "refusal":
        raise ImportInputError("Não foi possível ler esta foto. Use a planilha ou cole o texto.")
    if response.stop_reason == "max_tokens":
        raise ImportInputError("A foto tem anotações demais para ler de uma vez. Envie fotos de partes menores.")
    text_block = next((block.text for block in response.content if getattr(block, "type", "") == "text"), "")
    try:
        payload = json.loads(text_block)
        days = payload.get("days") or []
    except (ValueError, AttributeError) as exc:
        raise ImportInputError("Não foi possível ler a foto. Use a planilha ou cole o texto.") from exc
    lines = []
    for item in days[:MAX_ROWS]:
        if not isinstance(item, dict):
            continue
        date_text = clean_note(item.get("date"))[:12]
        times = [clean_note(t)[:8] for t in (item.get("times") or []) if isinstance(t, str)][:MAX_TIMES_PER_DAY + 4]
        note = clean_note(item.get("note"))
        lines.append(" ".join(part for part in [date_text, " ".join(times), note] if part))
    if not lines:
        reason = clean_note(payload.get("unreadable") if isinstance(payload, dict) else "")
        message = "Não encontramos dias e horários nesta foto."
        if reason:
            message += f" Motivo: {reason}"
        raise ImportInputError(message)
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------
# Periodo permitido e conferencia das linhas
# ---------------------------------------------------------------------------------------------

def _local_bounds(day_from, day_to):
    tz = timezone.get_current_timezone()
    return (
        timezone.make_aware(datetime.combine(day_from, time.min), tz),
        timezone.make_aware(datetime.combine(day_to, time.max), tz),
    )


def start_date_is_explicit(contract):
    """O inicio do atendimento foi escolhido pela pessoa (nao ficou no padrao = dia do cadastro).

    Inicio que a propria importacao adiantou tambem nao conta como escolha da pessoa: senao uma
    segunda importacao (dias ainda mais antigos) ficaria barrada pelo inicio que a primeira gravou.
    """
    from .models import HourImport

    if not contract.start_date or not contract.created_at:
        return bool(contract.start_date)
    if contract.start_date == timezone.localdate(contract.created_at):
        return False
    moved_by_import = HourImport.objects.filter(
        contract=contract,
        status=HourImport.Status.CONFIRMED,
        previous_start_date__isnull=False,
        first_day=contract.start_date,
    ).exists()
    return not moved_by_import


@dataclass
class ImportWindow:
    today: date
    floor: date
    ceiling: date
    first_own_day: date | None
    start_date: date | None
    start_explicit: bool
    end_date: date | None

    @property
    def is_open(self):
        return self.floor <= self.ceiling


def first_own_day(contract):
    from .models import Punch

    first = (
        Punch.objects.filter(contract=contract, hour_import__isnull=True)
        .order_by("timestamp")
        .values_list("timestamp", flat=True)
        .first()
    )
    return timezone.localtime(first).date() if first else None


def import_window(contract, today=None):
    today = today or timezone.localdate()
    first_own = first_own_day(contract)
    ceiling = today - timedelta(days=1)
    if first_own:
        ceiling = min(ceiling, first_own - timedelta(days=1))
    if contract.end_date:
        ceiling = min(ceiling, contract.end_date)
    floor = today - timedelta(days=MAX_DAYS_BACK)
    explicit = start_date_is_explicit(contract)
    if explicit and contract.start_date:
        floor = max(floor, contract.start_date)
    return ImportWindow(today, floor, ceiling, first_own, contract.start_date, explicit, contract.end_date)


def _occupied_days(contract, day_from, day_to):
    from .models import Punch

    start_dt, end_dt = _local_bounds(day_from, day_to)
    return {
        timezone.localtime(ts).date()
        for ts in Punch.objects.filter(contract=contract, timestamp__range=(start_dt, end_dt)).values_list(
            "timestamp", flat=True
        )
    }


def _locked_days(contract, day_from, day_to):
    from .models import ServiceReport

    locked = {}
    reports = (
        ServiceReport.objects.filter(contract=contract, date_from__lte=day_to, date_to__gte=day_from)
        .exclude(status=ServiceReport.Status.CANCELED)
        .exclude(date_from__isnull=True)
        .exclude(date_to__isnull=True)
    )
    for report in reports:
        current = max(report.date_from, day_from)
        while current <= min(report.date_to, day_to):
            locked.setdefault(current, report)
            current += timedelta(days=1)
    return locked


def has_import_opportunity(contract, today=None):
    """Ainda ha dia vazio que pode ser importado para este cliente (link discreto nas telas)."""
    window = import_window(contract, today)
    if not window.is_open:
        return False
    occupied = _occupied_days(contract, window.floor, window.ceiling)
    locked = _locked_days(contract, window.floor, window.ceiling)
    total = (window.ceiling - window.floor).days + 1
    return len(occupied | set(locked)) < total


def _refusal_reason(day, window, occupied, locked):
    if day == window.today:
        return "Hoje você registra normalmente na tela Registrar horário."
    if day > window.today:
        return "Dia futuro."
    if day < window.today - timedelta(days=MAX_DAYS_BACK):
        return f"Mais de {MAX_DAYS_BACK} dias atrás: fora do limite da importação."
    if window.start_explicit and window.start_date and day < window.start_date:
        return f"Antes do início do atendimento com este cliente ({window.start_date:%d/%m/%Y})."
    if window.end_date and day > window.end_date:
        return f"Depois do encerramento do atendimento com este cliente ({window.end_date:%d/%m/%Y})."
    if window.first_own_day and day >= window.first_own_day:
        return (
            f"A importação vale só para os dias anteriores ao seu primeiro registro neste cliente "
            f"({window.first_own_day:%d/%m/%Y})."
        )
    if day in locked:
        return "Este dia faz parte de um relatório já gerado e está bloqueado."
    if day in occupied:
        return "Este dia já tem horários registrados."
    return ""


def evaluate_rows(contract, rows, today=None):
    """Confere cada linha contra as regras atuais (sempre no servidor). Devolve (linhas, resumo)."""
    window = import_window(contract, today)
    check_from = window.today - timedelta(days=MAX_DAYS_BACK)
    occupied = _occupied_days(contract, check_from, window.today)
    locked = _locked_days(contract, check_from, window.today)
    tz = timezone.get_current_timezone()
    seen = set()
    evaluated = []
    for row in rows:
        item = dict(row)
        item["problems"] = list(row.get("problems") or [])
        item["warnings"] = list(row.get("warnings") or [])
        day = None
        if item.get("date"):
            try:
                day = date.fromisoformat(item["date"])
            except ValueError:
                item["problems"].append("Data inválida.")
        times = []
        for value in item.get("times") or []:
            try:
                parsed = datetime.strptime(value, "%H:%M").time()
                times.append((parsed.hour, parsed.minute))
            except (TypeError, ValueError):
                item["problems"].append(f"Horário inválido: {value}")
        item["times"], _repeated = _unique_sorted_times(times)
        # O campo da previa mostra tambem o horario invalido: corrigir e escolha da pessoa, nunca
        # um descarte silencioso (senao "Atualizar previa" aceitaria a linha sem o horario errado).
        invalid_tokens = [p.split(": ", 1)[1] for p in item["problems"] if p.startswith("Horário inválido: ")]
        item["times_field"] = " ".join(item["times"] + invalid_tokens)
        reason = ""
        if item["problems"]:
            reason = item["problems"][0]
        elif day is None:
            reason = "Informe a data do dia."
        elif not item["times"]:
            reason = "Nenhum horário nesta linha."
        elif len(item["times"]) > MAX_TIMES_PER_DAY:
            reason = f"Mais de {MAX_TIMES_PER_DAY} horários no mesmo dia."
        elif day in seen:
            reason = "Dia repetido na lista. Junte os horários em uma só linha."
        else:
            reason = _refusal_reason(day, window, occupied, locked)
        if day and not reason:
            seen.add(day)
        local_times = [
            timezone.make_aware(datetime.combine(day, datetime.strptime(t, "%H:%M").time()), tz)
            for t in item["times"]
        ] if day and not item["problems"] else []
        seconds, incomplete = compute_day_total(local_times) if local_times else (0, False)
        if reason:
            status, status_label = STATUS_REFUSED, "Recusado"
        elif incomplete:
            status, status_label = STATUS_INCOMPLETE, "Incompleto"
        else:
            status, status_label = STATUS_OK, "OK"
        item.update(
            {
                "day": day,
                "weekday": WEEKDAYS_PT[day.weekday()] if day else "",
                "status": status,
                "status_label": status_label,
                "reason": reason,
                "total_seconds": 0 if reason else seconds,
                "total_hhmm": format_hhmm(0 if reason else seconds),
                "accepted": not reason,
            }
        )
        evaluated.append(item)
    accepted = [row for row in evaluated if row["accepted"]]
    summary = {
        "window": window,
        "accepted_days": len(accepted),
        "accepted_punches": sum(len(row["times"]) for row in accepted),
        "incomplete_days": sum(1 for row in accepted if row["status"] == STATUS_INCOMPLETE),
        "refused_days": len(evaluated) - len(accepted),
        "total_seconds": sum(row["total_seconds"] for row in accepted),
    }
    summary["total_hhmm"] = format_hhmm(summary["total_seconds"])
    summary["first_day"] = min((row["day"] for row in accepted), default=None)
    summary["last_day"] = max((row["day"] for row in accepted), default=None)
    summary["start_will_change"] = bool(
        summary["first_day"] and contract.start_date and not window.start_explicit
        and contract.start_date > summary["first_day"]
    )
    summary["signature"] = preview_signature(evaluated)
    return evaluated, summary


def preview_signature(evaluated_rows):
    """Impressao digital do que vai ser gravado: confirmar so vale para a previa que a pessoa viu."""
    canonical = sorted(
        (row["date"], tuple(row["times"]), row.get("note") or "")
        for row in evaluated_rows
        if row.get("accepted")
    )
    return hashlib.sha256(json.dumps(canonical).encode("utf-8")).hexdigest()[:32]


def storable_rows(evaluated_rows):
    """Linhas para guardar no rascunho (so dados, sem o resultado da conferencia)."""
    keep = ("line", "source", "date", "times", "note", "problems", "warnings")
    out = []
    for row in evaluated_rows:
        item = {key: row.get(key) for key in keep}
        item["problems"] = [p for p in (row.get("problems") or []) if p]
        item["warnings"] = list(row.get("warnings") or [])
        out.append(item)
    return out


def rows_from_post(post, draft_rows):
    """Linhas editadas na previa (o navegador so manda dados; a conferencia e refeita aqui)."""
    try:
        count = int(post.get("row_count") or 0)
    except ValueError:
        count = 0
    count = max(0, min(count, MAX_ROWS + 20))
    by_line = {str(row.get("line")): row for row in draft_rows or []}
    today = timezone.localdate()
    rows = []
    for index in range(count):
        prefix = f"row-{index}-"
        if post.get(prefix + "remove"):
            continue
        date_raw = (post.get(prefix + "date") or "").strip()[:20]
        times_raw = (post.get(prefix + "times") or "").strip()[:200]
        note_raw = post.get(prefix + "note") or ""
        line_raw = (post.get(prefix + "line") or "").strip()[:10]
        if not date_raw and not times_raw and not note_raw.strip():
            continue  # linha em branco para adicionar dia
        problems = []
        day = None
        if date_raw:
            try:
                day = date.fromisoformat(date_raw)
            except ValueError:
                day, _s, _e, problem = find_date(date_raw, today)
                if day is None:
                    problems.append(problem or "Data inválida.")
        times, time_problems = parse_times_field(times_raw)
        problems.extend(time_problems)
        original = by_line.get(line_raw) or {}
        row = _make_row(line_raw or "novo", original.get("source", ""), day, times, note_raw, problems)
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------------------------
# Criar rascunho, confirmar e desfazer
# ---------------------------------------------------------------------------------------------

def check_inputs(*, sheet=None, text="", photo=None):
    """Checagem rapida (antes de ler) do que foi enviado. Devolve a fonte escolhida."""
    chosen = [name for name, present in (("sheet", sheet), ("text", (text or "").strip()), ("photo", photo)) if present]
    if not chosen:
        return None
    if len(chosen) > 1:
        raise ImportInputError("Escolha só uma forma de importar por vez: planilha, texto ou foto.")
    if photo and not photo_import_enabled():
        raise ImportInputError("A leitura por foto não está disponível no momento. Use a planilha ou cole o texto.")
    if photo and getattr(photo, "size", 0) > MAX_PHOTO_BYTES:
        raise ImportInputError("A foto passou de 8 MB. Tire outra foto ou reduza o tamanho.")
    if sheet and getattr(sheet, "size", 0) > MAX_SHEET_BYTES:
        raise ImportInputError("A planilha passou de 2 MB. Envie só as colunas do modelo.")
    if text and len(text) > MAX_TEXT_CHARS:
        raise ImportInputError(f"O texto passou do limite de {MAX_TEXT_CHARS} caracteres. Envie em partes.")
    return chosen[0]


def create_draft(*, owner, contract, sheet=None, text="", photo=None):
    """Le o que foi enviado e cria a importacao em conferencia (nada vira horario aqui)."""
    from .models import HourImport

    source = check_inputs(sheet=sheet, text=text, photo=photo)
    if source is None:
        raise ImportInputError("Envie a planilha, cole o texto ou escolha a foto com seus horários.")
    filename = ""
    if source == "sheet":
        rows, table = parse_spreadsheet(sheet)
        raw_text = table_as_text(table)
        filename = (getattr(sheet, "name", "") or "")[-255:]
        source_value = HourImport.Source.SPREADSHEET
    elif source == "photo":
        raw_text = read_photo_text(photo)
        rows = parse_text(raw_text)
        filename = (getattr(photo, "name", "") or "")[-255:]
        source_value = HourImport.Source.PHOTO
    else:
        raw_text = text
        rows = parse_text(text)
        source_value = HourImport.Source.TEXT
    return HourImport.objects.create(
        owner=owner,
        contract=contract,
        source=source_value,
        raw_text=(raw_text or "")[:MAX_TEXT_CHARS],
        filename=clean_note(filename)[:255],
        rows=rows,
    )


def confirm_import(hour_import, rows, *, user, expected_signature, request_meta=None):
    """Grava os horarios aceitos, numa transacao so, refazendo toda a conferencia no servidor.

    Devolve (importacao, None) ou (None, linhas_conferidas) quando a previa mudou e precisa ser
    conferida de novo antes de confirmar.
    """
    from .models import Contract, HourImport, Punch

    with transaction.atomic():
        locked_import = HourImport.objects.select_for_update().get(pk=hour_import.pk, owner=user)
        if locked_import.status != HourImport.Status.DRAFT:
            raise ImportConflict("Esta importação já foi confirmada ou descartada.")
        # Trava o cliente: duas importacoes (ou duas abas) confirmando ao mesmo tempo esperam a vez.
        contract = Contract.objects.select_for_update().get(pk=locked_import.contract_id)
        employee = contract.employee
        if (
            not contract.is_active
            or employee.user_id != user.id
            or not employee.is_active
        ):
            raise ImportConflict("Este cliente está pausado ou indisponível. Reative o cliente para importar.")
        evaluated, summary = evaluate_rows(contract, rows)
        if not expected_signature or summary["signature"] != expected_signature:
            locked_import.rows = storable_rows(evaluated)
            locked_import.save(update_fields=["rows"])
            return None, (evaluated, summary)
        accepted = [row for row in evaluated if row["accepted"]]
        if not accepted:
            raise ImportConflict("Nenhum dia da prévia pode ser importado. Corrija as linhas recusadas.")

        tz = timezone.get_current_timezone()
        now = timezone.now()
        imported_on = timezone.localdate(now).isoformat()
        meta = request_meta or {}
        created = 0
        for row in accepted:
            for value in row["times"]:
                moment = datetime.strptime(value, "%H:%M").time()
                Punch.objects.create(
                    contract=contract,
                    timestamp=timezone.make_aware(datetime.combine(row["day"], moment), tz),
                    is_manual=True,
                    note=row.get("note") or "",
                    hour_import=locked_import,
                    audit_payload={
                        "source": "WEB_PROFESSIONAL_IMPORT",
                        "origin": "import",
                        "recorded_from": "hour_import",
                        "hour_import_id": str(locked_import.id),
                        "import_source": locked_import.source,
                        "imported_on": imported_on,
                        "user_id": str(user.id),
                        "employee_id": str(contract.employee_id),
                        "company_id": str(contract.company_id),
                        "contract_id": str(contract.id),
                        "company_name": contract.company.name,
                        "local_date": row["day"].isoformat(),
                        "local_time": f"{value}:00",
                        "request_user_agent": (meta.get("user_agent") or "")[:180],
                    },
                )
                created += 1

        first_day = min(row["day"] for row in accepted)
        last_day = max(row["day"] for row in accepted)
        previous_start = None
        if contract.start_date and contract.start_date > first_day and not summary["window"].start_explicit:
            previous_start = contract.start_date
            contract.start_date = first_day
            contract.save(update_fields=["start_date"])

        locked_import.status = HourImport.Status.CONFIRMED
        locked_import.confirmed_at = now
        locked_import.rows = storable_rows(evaluated)
        locked_import.days_count = len(accepted)
        locked_import.punches_count = created
        locked_import.first_day = first_day
        locked_import.last_day = last_day
        locked_import.previous_start_date = previous_start
        locked_import.save(
            update_fields=[
                "status", "confirmed_at", "rows", "days_count", "punches_count", "first_day", "last_day",
                "previous_start_date",
            ]
        )
    return locked_import, None


def undo_blocker(hour_import, now=None):
    """Motivo para nao poder desfazer ("" quando pode)."""
    from .models import HourImport

    now = now or timezone.now()
    if hour_import.status != HourImport.Status.CONFIRMED:
        return "Só é possível desfazer uma importação confirmada."
    if not hour_import.confirmed_at or now > hour_import.undo_deadline:
        return "O prazo de 24 horas para desfazer esta importação terminou."
    if hour_import.first_day and hour_import.last_day:
        locked = _locked_days(hour_import.contract, hour_import.first_day, hour_import.last_day)
        imported_days = {
            timezone.localtime(ts).date()
            for ts in hour_import.punches.values_list("timestamp", flat=True)
        }
        if imported_days & set(locked):
            return "Um relatório já gerado inclui dias desta importação, por isso ela não pode mais ser desfeita."
    return ""


def undo_import(hour_import, *, user):
    from .models import Contract, HourImport, Punch

    with transaction.atomic():
        locked_import = HourImport.objects.select_for_update().get(pk=hour_import.pk, owner=user)
        contract = Contract.objects.select_for_update().get(pk=locked_import.contract_id)
        blocker = undo_blocker(locked_import)
        if blocker:
            raise ImportConflict(blocker)
        now = timezone.now()
        Punch.objects.filter(hour_import=locked_import).update(
            is_cancelled=True, cancelled_at=now, cancelled_by=user
        )
        if (
            locked_import.previous_start_date
            and contract.start_date == locked_import.first_day
            and not Punch.objects.filter(
                contract=contract,
                timestamp__lt=_local_bounds(locked_import.previous_start_date, locked_import.previous_start_date)[0],
            ).exists()
        ):
            contract.start_date = locked_import.previous_start_date
            contract.save(update_fields=["start_date"])
        locked_import.status = HourImport.Status.UNDONE
        locked_import.undone_at = now
        locked_import.save(update_fields=["status", "undone_at"])
    return locked_import
