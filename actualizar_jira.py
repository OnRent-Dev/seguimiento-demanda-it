#!/usr/bin/env python3
"""Actualiza el RAW incrustado en el HTML existente desde Jira Cloud.
No publica si alguna consulta falla o queda incompleta.
"""
import base64
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent
HTML = ROOT / 'index.html'
URL = os.environ['JIRA_URL'].rstrip('/')
EMAIL = os.environ['JIRA_EMAIL']
TOKEN = os.environ['JIRA_API_TOKEN']
AUTH = 'Basic ' + base64.b64encode(f'{EMAIL}:{TOKEN}'.encode()).decode()
FIELDS = ['summary','issuetype','project','parent','status','priority','labels','created',
          'statuscategorychangedate','description','duedate','issuelinks',
          'customfield_10015','customfield_11001','customfield_11004',
          'customfield_11005','customfield_11006','customfield_11007',
          'customfield_11008','customfield_10998']
CUSTOM = {'customfield_10015':'Fecha de inicio', 'customfield_11001':'Ticket',
          'customfield_11004':'Tipo de solicitud','customfield_11005':'Departamento solicitante',
          'customfield_11006':'Línea de negocio','customfield_11007':'Sociedad',
          'customfield_11008':'Sistema','customfield_10998':'PO',
          }
PHASE_RE = re.compile(r'^(RN|RF1|RF2|AI|DD|PP)\b|an[aá]lisis de impacto|desarrollo|plan de pruebas', re.I)
# Campos que se buscan por su nombre en Jira (no hace falta conocer su identificador).
EXTRA_FIELDS = ['Prioridad', 'Pendiente', 'Fecha de solicitud', 'Jefe de Proyecto', 'Fecha Fin', 'Resumen estado']
USER_FIELDS = set()


def is_phase(issue):
    return bool(PHASE_RE.search(((issue.get('fields') or {}).get('issuetype') or {}).get('name') or ''))


def request_json(path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(URL + path, data=data, method='POST' if payload is not None else 'GET', headers={
        'Authorization': AUTH, 'Accept':'application/json', 'Content-Type':'application/json'})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=45) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 502, 503, 504) and attempt < 4:
                delay = exc.headers.get('Retry-After', '')
                time.sleep(min(60, int(delay) if delay.isdigit() else 2 ** attempt))
                continue
            raise RuntimeError(f'Jira HTTP {exc.code}: {exc.read(500).decode(errors="replace")}') from exc
    raise RuntimeError('No se pudo consultar Jira')


def search(jql):
    issues, token, seen = [], None, set()
    for _ in range(100):
        body = {'jql':jql, 'fields':FIELDS, 'maxResults':100}
        if token:
            body['nextPageToken'] = token
        page = request_json('/rest/api/3/search/jql', body)
        if not isinstance(page.get('issues'), list):
            raise RuntimeError('Respuesta de Jira sin issues')
        issues.extend(page['issues'])
        token = page.get('nextPageToken')
        if page.get('isLast') is True or (not token and page.get('isLast') is not False):
            return issues
        if not token or token in seen:
            raise RuntimeError('Paginacion incompleta de Jira')
        seen.add(token)
    raise RuntimeError('Demasiadas paginas de Jira')


def resolve_extra_fields():
    """Añade a la consulta los campos de EXTRA_FIELDS que existan en Jira. Si no se pueden leer, sigue sin ellos."""
    try:
        fields = request_json('/rest/api/3/field')
    except Exception as exc:
        print(f'Aviso: no se han podido leer los campos de Jira ({exc}); se continúa sin los campos nuevos')
        return
    wanted = {n.lower(): n for n in EXTRA_FIELDS}
    for fld in fields:
        name = (fld.get('name') or '').strip()
        if fld.get('custom') and name.lower() in wanted and fld['id'] not in CUSTOM:
            CUSTOM[fld['id']] = wanted.pop(name.lower())
            FIELDS.append(fld['id'])
            if (fld.get('schema') or {}).get('type') == 'user' or (fld.get('schema') or {}).get('items') == 'user':
                USER_FIELDS.add(fld['id'])
    if wanted:
        print('Aviso: campos no encontrados en Jira: ' + ', '.join(wanted.values()))


def chunks(items, size=50):
    for i in range(0, len(items), size):
        yield items[i:i+size]


def by_keys(keys):
    result = []
    for group in chunks(sorted(set(keys))):
        if group:
            result += search('key in (' + ','.join(group) + ')')
    got = {x['key'] for x in result}
    missing = set(keys) - got
    if missing:
        raise RuntimeError('Incidencias vinculadas no accesibles: ' + ', '.join(sorted(missing)[:12]))
    return result


def convert(issue, keep_description=False):
    f = issue.get('fields') or {}
    if not keep_description:
        # El informe solo muestra la descripcion de las Solicitudes: no se publica el resto.
        f.pop('description', None)
    for key in USER_FIELDS:
        # De las personas solo se publica el nombre visible.
        v = f.get(key)
        if isinstance(v, list):
            f[key] = [{'displayName': u.get('displayName')} for u in v if isinstance(u, dict)]
        elif isinstance(v, dict):
            f[key] = {'displayName': v.get('displayName')}
    cf = {name: {'id': key, 'value': f.get(key)} for key, name in CUSTOM.items()}
    f['customFields'] = cf
    return {'id':issue.get('id'), 'key':issue['key'], 'fields':f}


def main():
    text = HTML.read_text(encoding='utf-8')
    if not re.search(r'const RAW\s*=\s*\{', text) or "const SNAP = '" not in text:
        raise RuntimeError('No se reconoce la estructura del HTML original')
    resolve_extra_fields()
    gd = search('project = GD ORDER BY key ASC')
    if not gd:
        raise RuntimeError('No se han encontrado incidencias en GD; no se publica')
    # El tablero solo muestra Proyectos y Evolutivos: las Incidencias/Peticiones no se publican.
    def es_incidencia(x):
        return 'incidencia' in (((x.get('fields') or {}).get('customfield_11004') or {}).get('value') or '').lower()
    solicitudes = [x for x in gd if not is_phase(x) and not es_incidencia(x)]
    fases = [x for x in gd if is_phase(x)]
    solicitud_keys = {x['key'] for x in solicitudes}
    fases = [x for x in fases if ((x.get('fields') or {}).get('parent') or {}).get('key') in solicitud_keys]
    # Leer enlaces en GD. No se depende de la direccion inward/outward.
    linked_keys = set()
    for item in solicitudes:
        for link in item.get('fields',{}).get('issuelinks') or []:
            other = link.get('outwardIssue') or link.get('inwardIssue') or {}
            key = other.get('key', '')
            if key and not key.startswith('GD-'):
                linked_keys.add(key)
    ejecucion = by_keys(linked_keys)
    # Las relaciones deben apuntar desde la ejecucion hacia la solicitud GD.
    # La funcion existente del informe lee outwardIssue/inwardIssue sin depender del sentido.
    for item in ejecucion:
        f = item['fields']
        f['issuelinks'] = [l for l in (f.get('issuelinks') or [])
                           if ((l.get('outwardIssue') or l.get('inwardIssue') or {}).get('key') in solicitud_keys)]
    parent_keys = [x['key'] for x in ejecucion if (x.get('fields',{}).get('issuetype') or {}).get('hierarchyLevel', 0) >= 1]
    hijas = []
    for group in chunks(parent_keys):
        if group:
            hijas.extend(search('parent in (' + ','.join(group) + ') ORDER BY key ASC'))
    raw = {name:{'data':{'issues':[convert(x, name == 'solicitudes') for x in values], 'isLast':True}}
           for name, values in [('solicitudes',solicitudes),('fases',fases),('ejecucion',ejecucion),('hijas',hijas)]}
    # JSON seguro dentro de <script> (evita cierre accidental de etiqueta).
    raw_json = json.dumps(raw, ensure_ascii=False, separators=(',',':')).replace('<','\\u003c')
    new_text, n = re.subn(r'const RAW\s*=\s*\{.*?\};\s*</script>',
                          lambda _: 'const RAW = ' + raw_json + ';</script>', text, count=1, flags=re.S)
    if n != 1:
        raise RuntimeError('No se ha podido sustituir RAW')
    now = dt.datetime.now(dt.timezone.utc).astimezone(dt.timezone(dt.timedelta(hours=1)))
    # Hora real de Madrid, con cambio horario automatico.
    from zoneinfo import ZoneInfo
    now = dt.datetime.now(ZoneInfo('Europe/Madrid'))
    stamp = now.strftime('%Y-%m-%dT%H:%M:%S')
    display = now.strftime('%d/%m/%Y a las %H:%M')
    new_text, n = re.subn(r"const SNAP = '[^']*';", "const SNAP = '" + stamp + "';", new_text, count=1)
    if n != 1:
        raise RuntimeError('No se ha podido actualizar SNAP')
    new_text = re.sub(r'Datos de Jira del \d{2}/\d{2}/\d{4} a las \d{2}:\d{2}',
                      'Datos de Jira del ' + display, new_text)
    new_text = re.sub(r'<title>.*?</title>', '<title>onrent® · Gestión de la Demanda Tecnológica · ' + display + '</title>', new_text, count=1)
    if len(solicitudes) == 0:
        raise RuntimeError('Extraccion vacia')
    HTML.write_text(new_text, encoding='utf-8')
    print(f'Actualizado: {len(solicitudes)} solicitudes, {len(fases)} fases, '
          f'{len(ejecucion)} elementos vinculados, {len(hijas)} hijas; {display}')


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print(f'ERROR: {e}', file=sys.stderr)
        sys.exit(1)
